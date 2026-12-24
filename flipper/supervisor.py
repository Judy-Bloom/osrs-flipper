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
never stored. Stalled offers (no fill progress for 10 min) are handled
autonomously: step over/under the last print (capped), and after a few
steps free the slot (abort; partial buys go through
abort_remaining_and_sell). Sell-side steps never cross below breakeven.

Trading rules (v1 model):
- Placement: strategy.rank() candidates only (F2P, fresh prints, margin
  net of tax, slot-economics floor >=50Kgp and >=1,000gp/slot-h at an
  assumed 10% queue share), sized to inventory cash minus buffer so the
  bank is never pulled.
- Completions: collect via offer view; buy flips relist at the planned
  or fresh high (All qty, floor + net-margin checks fail-closed).
- Stalls: reprice one step over/under the last print, max 3 steps,
  then free the slot.
- Hold-for-rebound (owner policy 2026-12-24): inventory stacks with a
  ledger cost basis and no active offer are HELD, not force-sold - the
  slot stays free for new flips. They relist only when the fresh high
  clears cost + tax + min margin and the slot floor.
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
                 poll_s: float = 15.0, pin_env: str = "OSRS_GE_PIN",
                 stall_s: float = STALL_WARN_S, max_stall_steps: int = 3,
                 allow_overnight: bool = False):
        self.cfg = cfg
        self.client = client
        self.poll_s = poll_s
        self.pin_env = pin_env
        self.stall_s = stall_s
        self.max_stall_steps = max_stall_steps
        # Overnight lowballs (deep under active market) park only in
        # slots left over after day candidates - never prime trading.
        self.allow_overnight = allow_overnight
        self.ledger = Ledger(cfg.db_path)
        self._sell_plan: dict[int, int] = {}        # item_id -> sell price
        self._recorded_buys: set[tuple] = set()     # buy fills logged this run
        # stall tracking: key -> [first_flat_ts, completed_then, steps_taken]
        self._seen: dict[tuple, list] = {}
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

    def _bridge_inventory_entry(self, item_id: int,
                                name: str | None = None) -> tuple[int, int] | None:
        """(slot, quantity) of the unique inventory stack of item_id per
        GE Bridge, or None if absent/ambiguous. Falls back to name match
        when `name` is given: edit-cancelled sell offers return items
        NOTED (different id, e.g. steel 1119 -> 1120; observed live
        2026-12-24), so id-only lookup would miss them."""
        state = ps.read_ge_bridge_state()
        if not state:
            return None
        items = state.get("inventory", {}).get("items", {})
        rows = items.values() if isinstance(items, dict) else items
        hits = [(it.get("slot"), it.get("quantity")) for it in rows
                if isinstance(it, dict) and it.get("id") == item_id]
        if not hits and name:
            hits = [(it.get("slot"), it.get("quantity")) for it in rows
                    if isinstance(it, dict)
                    and str(it.get("name", "")).casefold() == name.casefold()]
        return hits[0] if len(hits) == 1 else None

    def _bridge_inventory_slot(self, item_id: int,
                               name: str | None = None) -> int | None:
        entry = self._bridge_inventory_entry(item_id, name)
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
                                self.cfg, self.ledger, one_hour=c.one_hour(),
                                include_lowball=self.allow_overnight)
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
            entry = self._bridge_inventory_entry(item_id, offer.get("itemName"))
            return entry is not None and entry[1] >= filled
        self._wait_bridge(_collected, 45.0)  # inventory section lags (heartbeat)
        entry = self._bridge_inventory_entry(item_id, offer.get("itemName"))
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

    def _discover_held(self, state: dict) -> list[dict]:
        """Held inventory stacks: tradeable items with a ledger cost
        basis and no active GE offer. These are deliberately sat on
        (owner policy: hold for a rebound, keep the slot free) rather
        than force-sold. Noted stacks match cost via id-1 (noted =
        unnoted+1 pattern verified live). Sub-floor remnants (wine,
        bones) are excluded by the slot floor on guide value."""
        offers = self._offers(state)
        active_names = {str(o.get("itemName", "")).casefold()
                        for o in offers if not self._is_empty(o)}
        items = state.get("inventory", {}).get("items", {})
        rows = items.values() if isinstance(items, dict) else items
        held = []
        for it in rows:
            if not isinstance(it, dict) or it.get("id") in (ps.COINS_ITEM_ID, ps.PLATINUM_ITEM_ID):
                continue
            name = str(it.get("name", ""))
            if name.casefold() in active_names:
                continue
            base_id = it["id"]
            cost = self.ledger.last_buy_price(base_id)
            if cost is None and self.ledger.last_buy_price(base_id - 1) is not None:
                base_id -= 1
                cost = self.ledger.last_buy_price(base_id)
            if cost is None:
                continue
            qty = int(it.get("quantity") or 0)
            guide = int(it.get("price") or cost)
            if qty * guide < self.cfg.min_order_value_gp:
                continue
            held.append({"slot": it.get("slot"), "qty": qty, "name": name,
                         "item_id": base_id, "cost": cost})
        return held

    def _relist_held(self, state: dict, offers: list[dict]) -> list[str]:
        """Relist held stacks only when the rebound is real: fresh high
        clears cost + tax + min margin, value clears the slot floor,
        and a slot is free. Otherwise stay silently held."""
        out = []
        empty = [o["slot"] for o in offers if self._is_empty(o) and "slot" in o]
        if not empty:
            return out
        for h in self._discover_held(state):
            lat = self._fresh_latest(h["item_id"])
            high = lat.high if lat else None
            if not high:
                continue
            if high - self._tax(high) - h["cost"] < self.cfg.min_margin_gp:
                continue
            if h["qty"] * high < self.cfg.min_order_value_gp:
                continue
            if self.client.input.dry_run:
                out.append(f"held {h['qty']}x {h['name']}: rebound @high {high:,} clears "
                           f"cost basis {h['cost']:,} - would relist (slot {empty[0]})")
                continue
            if not self._ensure_open():
                out.append(f"held {h['name']}: rebound detected but GE not open - deferred")
                continue
            st = self.client.setup_sell_offer(h["slot"], h["qty"], high,
                                              slot_index=empty[0], confirm=True,
                                              item_id=h["item_id"], direct=True,
                                              sell_all=True)
            if st is State.GE_OPEN:
                out.append(f"held {h['qty']}x {h['name']}: relisted @{high:,} on rebound "
                           f"(cost basis {h['cost']:,})")
                empty.remove(empty[0])
            else:
                out.append(f"held {h['name']}: relist failed (state={st.value}); still held")
        return out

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

        def _pick(slot: int, horizon: str):
            for cand in candidates:
                if cand.horizon != horizon:
                    continue
                if cand.item_id in active_ids or cand.item_id in placed_ids:
                    continue
                qty = min(cand.achievable_qty,
                          available // cand.buy_price if cand.buy_price else 0)
                if qty * cand.buy_price < self.cfg.min_order_value_gp:
                    continue
                return cand, qty
            return None

        for slot in empty:
            # day flips first; overnight lowballs only into slots a day
            # candidate didn't take (and only when the lane is enabled)
            chosen = _pick(slot, "day")
            if chosen is None and self.allow_overnight:
                chosen = _pick(slot, "overnight")
            if chosen is None:
                actions.append(f"slot {slot}: no candidate clears cash/floor this cycle")
                continue
            cand, qty = chosen
            if self.client.input.dry_run:
                actions.append(f"slot {slot}: would buy {qty}x {cand.name} @{cand.buy_price:,} "
                               f"[{cand.horizon}; sell plan @{cand.sell_price:,}]")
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
                               f"[{cand.horizon}; sell plan @{cand.sell_price:,}]")
            else:
                actions.append(f"slot {slot}: buy of {cand.name} failed "
                               f"(state={state.value}); stopping placements")
                break
        return actions

    def _fresh_latest(self, item_id: int, max_age_s: float = 1800.0):
        """Wiki latest print row if either side traded within max_age_s."""
        from .prices import PricesClient
        try:
            lat = PricesClient(self.cfg.prices_base,
                               self.cfg.user_agent).latest().get(item_id)
        except Exception:
            return None
        if lat is None:
            return None
        ages = [time.time() - t for t in (lat.high_time, lat.low_time) if t]
        return lat if ages and min(ages) <= max_age_s else None

    @staticmethod
    def _tax(price: int) -> int:
        return min(price // 50, 5_000_000)

    def _stall_target(self, offer: dict) -> tuple[int | None, str]:
        """Next price for a stalled offer: step over/under the last
        print. Returns (target, why) or (None, why) if autonomous
        repricing would break margin/breakeven - those stay flagged."""
        listed = offer["listedPrice"]
        lat = self._fresh_latest(offer["itemId"])
        if lat is None:
            return None, "no fresh print to step over/under"
        if offer["state"] == "BUYING":
            target = lat.low + 1 if lat.low and lat.low > listed else int(listed * 1.01) + 1
            # A stale/outlier low print can leave us far under the active
            # market even after stepping over it (herring @50 vs avg 146).
            # Stepping toward the 5m average low (capped by the +3% rule
            # below) converges on the actively-traded price instead.
            try:
                from .prices import PricesClient
                fm = PricesClient(self.cfg.prices_base,
                                  self.cfg.user_agent).five_min().get(offer["itemId"])
                if fm is not None and fm.avg_low and fm.avg_low > target:
                    target = min(int(fm.avg_low), int(listed * 1.03) + 1)
            except Exception:
                pass
            if target <= listed or target > listed * 1.03:
                return None, f"step to {target:,} outside +3% cap"
            if lat.high and lat.high - self._tax(lat.high) - target <= 0:
                return None, "step would erase margin at current high"
            return target, "over last low print"
        # SELLING: never step below breakeven (last recorded buy + tax)
        target = lat.high - 1 if lat.high and lat.high < listed else int(listed * 0.99)
        cost = self.ledger.last_buy_price(offer["itemId"])
        if cost is not None and target - self._tax(target) <= cost:
            return None, f"step to {target:,} would cross breakeven (cost {cost:,})"
        if target >= listed:
            return None, "no lower step available"
        return target, "under last high print"

    def _recover_cancelled_offer(self, offer: dict, target: int) -> str:
        """Self-heal after a failed stall reprice. Opening the edit
        screen cancels the original offer immediately (observed live
        2026-12-24: steel sell @984 cancelled on pencil-open, verify
        failed, items returned noted) - so a failed edit may leave the
        slot EMPTY with items/refund in inventory. Restore the offer:
        sells relist at target; zero-fill buys re-place at target;
        partial buys sell the collected fills at the fresh high."""
        slot = offer["slot"]
        item_id = offer["itemId"]
        name = offer.get("itemName")
        state = ps.read_ge_bridge_state() or {}
        now_offer = state.get("grandExchange", {}).get("offers", {}).get(str(slot), {})
        if not self._is_empty(now_offer):
            return f"slot {slot}: edit failed but offer intact; no recovery needed"
        if offer["state"] == "SELLING":
            self._wait_bridge(
                lambda: self._bridge_inventory_entry(item_id, name) is not None, 45.0)
            entry = self._bridge_inventory_entry(item_id, name)
            if entry is None:
                return f"slot {slot}: offer cancelled, items not located - MANUAL CHECK"
            st = self.client.setup_sell_offer(entry[0], entry[1], target,
                                              slot_index=slot, confirm=True,
                                              item_id=item_id, direct=True,
                                              sell_all=True)
            return (f"slot {slot}: recovered cancelled sell, relisted {entry[1]}x "
                    f"{name} @{target:,} (state={st.value})")
        # BUYING: filled units (if any) auto-collected; remainder refunded
        entry = self._bridge_inventory_entry(item_id, name)
        filled = offer.get("completedQuantity") or 0
        if filled and entry is not None:
            sell_price = self._sell_plan.get(item_id) or self._fresh_sell_price(item_id)
            if sell_price and entry[1] * sell_price >= self.cfg.min_order_value_gp:
                st = self.client.setup_sell_offer(entry[0], entry[1], sell_price,
                                                  slot_index=slot, confirm=True,
                                                  item_id=item_id, direct=True,
                                                  sell_all=True)
                return (f"slot {slot}: recovered partial buy - relisted {entry[1]}x "
                        f"{name} @{sell_price:,} (state={st.value}); remainder dropped")
            return (f"slot {slot}: recovered partial buy - {entry[1]}x {name} held "
                    "in inventory (below floor/no price)")
        icon = None
        try:
            from .prices import PricesClient
            m = PricesClient(self.cfg.prices_base,
                             self.cfg.user_agent).mapping().get(item_id)
            icon = m.icon if m else None
        except Exception:
            pass
        st = self.client.setup_buy_offer(name, offer["totalQuantity"], target,
                                         slot_index=slot, confirm=True,
                                         item_id=item_id, icon_file=icon)
        return (f"slot {slot}: recovered cancelled buy, re-placed "
                f"{offer['totalQuantity']}x {name} @{target:,} (state={st.value})")

    def _free_stalled_slot(self, offer: dict) -> str:
        """Last resort after max_stall_steps: free the slot. Partial
        buys use the generic relist action; the rest abort (refund /
        items back to inventory)."""
        slot = offer["slot"]
        if offer.get("state") == "BUYING" and (offer.get("completedQuantity") or 0) > 0:
            r = self.abort_remaining_and_sell(slot)
            return f"slot {slot}: stall-relief relist -> {r.get('status') or r.get('error')}"
        st = self.client.abort_offer(slot)
        return f"slot {slot}: aborted stalled {offer.get('itemName')} (state={st.value})"

    def _stall_actions(self, offers: list[dict]) -> list[str]:
        """Autonomous stall handling (makes the loop runnable without an
        operator watching): flat for stall_s -> reprice one step
        over/under the last print; after max_stall_steps flat -> free
        the slot. Progress resets the clock and step count."""
        out = []
        now = time.time()
        for o in offers:
            if self._is_empty(o) or self._is_complete(o):
                continue
            key = (o["slot"], o.get("itemId"), o.get("totalQuantity"))
            done = o.get("completedQuantity") or 0
            entry = self._seen.get(key) or [now, done, 0]
            if done != entry[1]:
                entry = [now, done, 0]
            self._seen[key] = entry
            if now - entry[0] < self.stall_s:
                continue
            flat_min = (now - entry[0]) / 60
            if entry[2] >= self.max_stall_steps:
                if self.client.input.dry_run:
                    out.append(f"STALL slot {o['slot']}: {o.get('itemName')} flat "
                               f"{flat_min:.0f}min after {entry[2]} steps - would free slot")
                elif self._ensure_open():
                    out.append(self._free_stalled_slot(o))
                    self._seen.pop(key, None)
                continue
            target, why = self._stall_target(o)
            if target is None:
                out.append(f"STALL slot {o['slot']}: {o.get('itemName')} flat "
                           f"{flat_min:.0f}min - holding price ({why})")
                entry[0] = now  # re-check next stall window, don't spam
                continue
            if self.client.input.dry_run:
                out.append(f"STALL slot {o['slot']}: {o.get('itemName')} flat {flat_min:.0f}min "
                           f"- would reprice {o['listedPrice']:,}->{target:,} ({why})")
            elif self._ensure_open():
                st = self.client.edit_offer_price(o["slot"], target)
                if st is State.GE_OPEN:
                    out.append(f"STALL slot {o['slot']}: repriced {o.get('itemName')} "
                               f"{o['listedPrice']:,}->{target:,} ({why})")
                else:
                    out.append(f"STALL slot {o['slot']}: reprice failed (state={st.value})")
                    out.append(self._recover_cancelled_offer(o, target))
            entry[0] = now
            entry[2] += 1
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
        actions += self._stall_actions(offers)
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
        if state:
            held_actions = self._relist_held(state, offers)
            actions += held_actions
            if held_actions and not self.client.input.dry_run:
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
