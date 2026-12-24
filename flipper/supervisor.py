"""Supervised standalone trading loop (the single entrypoint).

State comes from the GE Bridge plugin (exact offers/fills/inventory,
written on every change) - vision is only used to click. Each cycle:

1. Completed buy  -> collect via offer view -> sell leg (All-button qty;
   fail-closed unless the stack, slot floor and net margin all check out).
2. Completed sell -> collect coins via offer view.
3. Empty F2P slot -> place the top ranked candidate that is not already
   active, fits inventory cash (bank is never pulled), and clears the
   slot-economics floor.

Dry-run (default) only reports what it would do. Live runs need the GE
PIN only if the pad appears: it is read from an env var per cycle and
never stored. Stalled offers (no fill progress for 10 min) are flagged
for the operator - auto-reprice/abort is deliberately not in v1.
"""
from __future__ import annotations

import os
import time

from .config import Config
from .ge import GEClient, State
from .ledger import Ledger
from . import plugin_state as ps

USABLE_SLOTS = (0, 1, 2)
STALL_WARN_S = 600          # flat progress this long -> flag the slot
RANK_TTL_S = 180            # Prices API bulk endpoints: at most ~3 min


class Supervisor:
    def __init__(self, cfg: Config, client: GEClient,
                 poll_s: float = 15.0, pin_env: str = "OSRS_GE_PIN"):
        self.cfg = cfg
        self.client = client
        self.poll_s = poll_s
        self.pin_env = pin_env
        self.ledger = Ledger(cfg.db_path)
        self._sell_plan: dict[int, int] = {}        # item_id -> sell price
        self._recorded_buys: set[tuple] = set()     # buy fills logged this run
        self._seen: dict[tuple, tuple[float, int, bool]] = {}  # stall tracking
        self._candidates = None
        self._mapping: dict = {}
        self._candidates_at = 0.0

    # -- Bridge state helpers -------------------------------------------------
    @staticmethod
    def _offers(state: dict) -> list[dict]:
        raw = state.get("grandExchange", {}).get("offers", {})
        return [raw.get(str(s), {}) for s in USABLE_SLOTS]

    @staticmethod
    def _is_empty(offer: dict) -> bool:
        return offer.get("state") == "EMPTY" or offer.get("itemId") is None

    @staticmethod
    def _is_complete(offer: dict) -> bool:
        """Fully filled but not yet collected (state stays BUYING/SELLING
        with remainingQuantity 0 until collection returns it to EMPTY)."""
        total = offer.get("totalQuantity") or 0
        return (total > 0 and offer.get("remainingQuantity") == 0
                and not Supervisor._is_empty(offer))

    def _pin(self) -> str | None:
        return os.environ.get(self.pin_env) or None

    def _ensure_open(self) -> bool:
        if self.client.input.dry_run:
            return True  # dry cycles only report; never click
        return self.client.ensure_ge_open(self._pin())

    def _bridge_inventory_entry(self, item_id: int) -> tuple[int, int] | None:
        """(slot, quantity) of the unique inventory stack of item_id per
        GE Bridge, or None if absent/ambiguous."""
        state = ps.read_ge_bridge_state()
        if not state:
            return None
        items = state.get("inventory", {}).get("items", {})
        rows = items.values() if isinstance(items, dict) else items
        hits = [(it.get("slot"), it.get("quantity")) for it in rows
                if isinstance(it, dict) and it.get("id") == item_id]
        return hits[0] if len(hits) == 1 else None

    def _bridge_inventory_slot(self, item_id: int) -> int | None:
        entry = self._bridge_inventory_entry(item_id)
        return entry[0] if entry else None

    def _wait_bridge(self, pred, timeout_s: float = 10.0) -> bool:
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            if pred():
                return True
            time.sleep(0.5 if not self.client.input.dry_run else 0.0)
            if self.client.input.dry_run:
                return False
        return False

    # -- ranking (cached; bulk Prices endpoints are rate-sensitive) ----------
    def _ranked(self):
        if self._candidates is not None and time.time() - self._candidates_at < RANK_TTL_S:
            return self._candidates
        from .prices import PricesClient
        from .strategy import rank
        c = PricesClient(self.cfg.prices_base, self.cfg.user_agent)
        self._mapping = c.mapping()
        self._candidates = rank(self._mapping, c.latest(), c.five_min(),
                                self.cfg, self.ledger, one_hour=c.one_hour())
        self._candidates_at = time.time()
        return self._candidates

    def _fresh_sell_price(self, item_id: int) -> int | None:
        """Current wiki high for an item (sell target when no plan was
        remembered at buy time, e.g. offers placed by earlier CLI runs)."""
        from .prices import PricesClient
        lat = PricesClient(self.cfg.prices_base,
                           self.cfg.user_agent).latest().get(item_id)
        if lat is None or not lat.high:
            return None
        if lat.high_time is None or time.time() - lat.high_time > self.cfg.max_price_age_h * 3600:
            return None
        return lat.high

    # -- cycle actions ---------------------------------------------------------
    def _collect_completed_sell(self, offer: dict) -> str:
        slot = offer["slot"]
        if self.client.input.dry_run:
            return f"slot {slot}: would collect coins for {offer.get('itemName')}"
        state = self.client.collect_offer_coins(slot)
        if state is State.GE_OFFER:
            state = self.client.back()

        def _slot_empty() -> bool:
            st = ps.read_ge_bridge_state() or {}
            off = st.get("grandExchange", {}).get("offers", {}).get(str(slot), {})
            return self._is_empty(off)

        ok = self._wait_bridge(_slot_empty, 10.0)
        return (f"slot {slot}: collected sell proceeds for {offer.get('itemName')} "
                f"(state={state.value}, bridge_empty={ok})")

    def _collect_completed_buy_and_sell(self, offer: dict) -> str:
        slot = offer["slot"]
        item_id = offer["itemId"]
        qty = offer["completedQuantity"]
        buy_price = offer["listedPrice"]
        name = offer.get("itemName")
        if self.client.input.dry_run:
            return (f"slot {slot}: would collect {qty}x {name} and place sell leg")
        key = (slot, item_id, qty, buy_price, offer.get("spent"))
        if key not in self._recorded_buys:
            self.ledger.record_buy(item_id, qty, buy_price)
            self._recorded_buys.add(key)
            print(f"  ledger: recorded buy fill {qty}x {name} @{buy_price}")
        state = self.client.collect_offer(slot)
        if state is not State.GE_OPEN:
            return f"slot {slot}: collect of {name} failed (state={state.value}); not selling"
        # Bridge inventory section can lag offers by up to a heartbeat
        # (30s) - observed live 2026-12-24: steel collected but absent
        # from inventory items for >20s while offers/coins updated.
        self._wait_bridge(lambda: self._bridge_inventory_slot(item_id) is not None, 45.0)
        inv_slot = self._bridge_inventory_slot(item_id)
        if inv_slot is None:
            return (f"slot {slot}: collected {name} but Bridge inventory locate "
                    "ambiguous/absent - holding, not selling blind")
        sell_price = self._sell_plan.get(item_id) or self._fresh_sell_price(item_id)
        if not sell_price:
            return f"slot {slot}: no fresh sell price for {name} - holding {qty} in inventory"
        tax = min(sell_price // 50, 5_000_000)
        if qty * sell_price < self.cfg.min_order_value_gp:
            return (f"slot {slot}: {name} value {qty * sell_price:,}gp below slot floor "
                    f"{self.cfg.min_order_value_gp:,}gp - holding in inventory")
        if sell_price - tax <= buy_price:
            return (f"slot {slot}: {name} sell@{sell_price} nets <= buy@{buy_price} "
                    "after tax - holding instead of selling at a loss")
        state = self.client.setup_sell_offer(inv_slot, qty, sell_price,
                                             slot_index=slot, confirm=True,
                                             item_id=item_id, direct=True,
                                             sell_all=True)
        if state is State.GE_OPEN:
            self._sell_plan.pop(item_id, None)
            return f"slot {slot}: sold {qty}x {name} @{sell_price} (inv slot {inv_slot}, All qty)"
        return f"slot {slot}: sell leg for {name} failed (state={state.value}); items held"

    def abort_remaining_and_sell(self, slot: int, sell_price: int | None = None) -> dict:
        """Generic action for a partially-filled BUY offer: abort the
        unfilled remainder (refund to inventory), collect the filled
        units, record the partial fill, then relist them for sale at
        `sell_price` (or the fresh wiki high) via the All button.
        Fail-closed at every step; this is the reusable version of the
        one-off steel-platebody script run live on 2026-12-24. Also the
        building block for a future loop rule (e.g. >90% filled but
        flat: cut the tail and flip what's in hand)."""
        result: dict = {"slot": slot, "action": "abort_remaining_and_sell"}
        state = ps.read_ge_bridge_state()
        if not state:
            return {**result, "error": "GE Bridge state unavailable"}
        offer = state.get("grandExchange", {}).get("offers", {}).get(str(slot), {})
        item_id = offer.get("itemId")
        filled = offer.get("completedQuantity") or 0
        total = offer.get("totalQuantity") or 0
        buy_price = offer.get("listedPrice") or 0
        result.update({"item": offer.get("itemName"), "item_id": item_id,
                       "filled": filled, "total": total, "buy_price": buy_price})
        if offer.get("state") != "BUYING" or not item_id or filled <= 0:
            return {**result, "error": "slot is not a partially-filled buy"}
        if filled >= total:
            return {**result, "error": "buy already complete; use collect/sell leg instead"}
        sell_price = sell_price or self._sell_plan.get(item_id) or self._fresh_sell_price(item_id)
        result["sell_price"] = sell_price
        if self.client.input.dry_run:
            return {**result, "dry_run": True,
                    "would": f"abort {total-filled} unfilled, collect {filled}, sell @{sell_price}"}
        if not sell_price:
            return {**result, "error": "no fresh sell price; leaving buy untouched"}
        if not self._ensure_open():
            return {**result, "error": "GE not open (PIN/session?)"}
        st = self.client.abort_offer(slot)
        if st is not State.GE_OPEN:
            return {**result, "error": f"abort did not reach slot list (state={st.value})"}
        def _collected() -> bool:
            entry = self._bridge_inventory_entry(item_id)
            return entry is not None and entry[1] >= filled
        self._wait_bridge(_collected, 45.0)  # inventory section lags (heartbeat)
        entry = self._bridge_inventory_entry(item_id)
        if entry is None or entry[1] < filled:
            return {**result, "error": "filled units not located in inventory after abort; holding"}
        inv_slot, inv_qty = entry
        key = (slot, item_id, filled, buy_price, "abort")
        if key not in self._recorded_buys:
            self.ledger.record_buy(item_id, filled, buy_price)
            self._recorded_buys.add(key)
            print(f"  ledger: recorded partial buy fill {filled}x {result['item']} @{buy_price}")
        tax = min(sell_price // 50, 5_000_000)
        if inv_qty * sell_price < self.cfg.min_order_value_gp:
            return {**result, "error": f"value {inv_qty*sell_price:,}gp below slot floor; holding in inventory",
                    "inv_slot": inv_slot, "inv_qty": inv_qty}
        if sell_price - tax <= buy_price:
            return {**result, "error": "sell nets <= buy after tax; holding in inventory",
                    "inv_slot": inv_slot, "inv_qty": inv_qty}
        st = self.client.setup_sell_offer(inv_slot, inv_qty, sell_price,
                                          slot_index=slot, confirm=True,
                                          item_id=item_id, direct=True,
                                          sell_all=True)
        if st is not State.GE_OPEN:
            return {**result, "error": f"sell leg failed (state={st.value}); units held in inventory",
                    "inv_slot": inv_slot, "inv_qty": inv_qty}
        return {**result, "status": "relisted", "inv_slot": inv_slot,
                "qty_sold": inv_qty, "expected_net_gp": inv_qty * (sell_price - tax - buy_price)}

    def _place_buys(self, offers: list[dict], coins: int | None) -> list[str]:
        actions = []
        empty = [o["slot"] for o in offers if self._is_empty(o) and "slot" in o]
        if not empty:
            return actions
        active_ids = {o.get("itemId") for o in offers if not self._is_empty(o)}
        available = (coins if coins is not None else self.cfg.inventory_cash_gp) - self.cfg.cash_buffer_gp
        try:
            candidates = self._ranked()
        except Exception as e:  # network/API failure must not kill the loop
            return [f"ranking failed ({e}); no buys placed this cycle"]
        placed_ids: set[int] = set()
        for slot in empty:
            chosen = None
            for cand in candidates:
                if cand.item_id in active_ids or cand.item_id in placed_ids:
                    continue
                qty = min(cand.achievable_qty,
                          available // cand.buy_price if cand.buy_price else 0)
                if qty * cand.buy_price < self.cfg.min_order_value_gp:
                    continue
                chosen = (cand, qty)
                break
            if chosen is None:
                actions.append(f"slot {slot}: no candidate clears cash/floor this cycle")
                continue
            cand, qty = chosen
            if self.client.input.dry_run:
                actions.append(f"slot {slot}: would buy {qty}x {cand.name} @{cand.buy_price:,} "
                               f"(top ranked; sell plan @{cand.sell_price:,})")
                placed_ids.add(cand.item_id)
                continue
            if not self._ensure_open():
                actions.append(f"slot {slot}: GE not open (PIN/session?) - buy skipped")
                break
            icon = self._mapping.get(cand.item_id).icon if cand.item_id in self._mapping else None
            state = self.client.setup_buy_offer(
                cand.name, qty, cand.buy_price, slot_index=slot,
                confirm=True, item_id=cand.item_id, icon_file=icon)
            if state is State.GE_OPEN:
                self._sell_plan[cand.item_id] = cand.sell_price
                placed_ids.add(cand.item_id)
                available -= qty * cand.buy_price
                actions.append(f"slot {slot}: bought {qty}x {cand.name} @{cand.buy_price:,} "
                               f"(sell plan @{cand.sell_price:,})")
            else:
                actions.append(f"slot {slot}: buy of {cand.name} failed "
                               f"(state={state.value}); stopping placements")
                break
        return actions

    def _stall_warnings(self, offers: list[dict]) -> list[str]:
        out = []
        now = time.time()
        for o in offers:
            if self._is_empty(o) or self._is_complete(o):
                continue
            key = (o["slot"], o.get("itemId"), o.get("totalQuantity"))
            done = o.get("completedQuantity") or 0
            first_ts, first_done, warned = self._seen.get(key, (now, done, False))
            if done != first_done:
                first_ts, first_done, warned = now, done, False
            self._seen[key] = (first_ts, first_done, warned)
            if not warned and now - first_ts >= STALL_WARN_S and done < (o.get("totalQuantity") or 0):
                out.append(f"STALL slot {o['slot']}: {o.get('itemName')} flat at "
                           f"{done}/{o.get('totalQuantity')} for {(now-first_ts)/60:.0f}min - "
                           "operator: reprice/abort via edit/abort CLI")
                self._seen[key] = (first_ts, first_done, True)
        return out

    # -- one cycle --------------------------------------------------------------
    def cycle(self) -> list[str]:
        state = ps.read_ge_bridge_state()
        if state is None:
            return ["GE Bridge state unavailable - skipping cycle (plugin down?)"]
        offers = self._offers(state)
        coins = ps.ge_bridge_inventory_coins(state)
        actions: list[str] = []
        print(f"[{time.strftime('%H:%M:%S')}] coins={coins:,} " if coins is not None else
              f"[{time.strftime('%H:%M:%S')}] coins=unknown ")
        for o in offers:
            if self._is_empty(o):
                print(f"  slot {o.get('slot')}: EMPTY")
            else:
                print(f"  slot {o.get('slot')}: {o.get('state')} {o.get('itemName')} "
                      f"@{o.get('listedPrice')} {o.get('completedQuantity')}/{o.get('totalQuantity')}")
        actions += self._stall_warnings(offers)
        # completions first (frees slots, realizes flips)
        pending = [o for o in offers if self._is_complete(o)]
        if pending and not self.client.input.dry_run and not self._ensure_open():
            actions.append("GE not open (PIN/session?) - completions deferred")
            pending = []
        for o in pending:
            if o.get("state") == "SELLING":
                actions.append(self._collect_completed_sell(o))
            else:
                actions.append(self._collect_completed_buy_and_sell(o))
        if pending:  # board may have changed; re-read before placing
            state = ps.read_ge_bridge_state()
            if state:
                offers = self._offers(state)
                coins = ps.ge_bridge_inventory_coins(state)
        actions += self._place_buys(offers, coins)
        for a in actions:
            print(f"  -> {a}")
        return actions

    def run(self, iterations: int | None = None) -> None:
        n = 0
        try:
            while iterations is None or n < iterations:
                self.client.input.assert_not_panicked()
                self.cycle()
                n += 1
                if iterations is None or n < iterations:
                    deadline = time.time() + self.poll_s
                    while time.time() < deadline:
                        self.client.input.assert_not_panicked()
                        time.sleep(min(1.0, deadline - time.time()))
        except KeyboardInterrupt:
            print("Stopped (Ctrl-C).")
        finally:
            self.ledger.close()
