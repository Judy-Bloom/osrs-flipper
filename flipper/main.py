"""CLI: prices | rank | capture | probe | run"""
from __future__ import annotations

import argparse
import time
from pathlib import Path

from .config import Config, ROOT
from .ge import GEClient


def _cfg(args) -> Config:
    cfg = Config.load(ROOT / "flipper" / "config.json" if (ROOT / "flipper" / "config.json").exists() else None)
    if args.dry_run is not None:
        cfg.dry_run = args.dry_run
    if args.title:
        cfg.window_title_contains = args.title
    return cfg


def cmd_prices(cfg: Config, args) -> None:
    from .prices import PricesClient
    c = PricesClient(cfg.prices_base, cfg.user_agent)
    lat = c.latest()
    print(f"{len(lat)} items with live prices")
    for iid in list(lat)[: args.limit]:
        v = lat[iid]
        print(f"  {iid}: high={v.high} low={v.low}")


def cmd_rank(cfg: Config, args) -> None:
    from .ledger import Ledger
    from .prices import PricesClient
    from .strategy import rank
    c = PricesClient(cfg.prices_base, cfg.user_agent)
    ledger = Ledger(cfg.db_path)
    try:
        results = rank(c.mapping(), c.latest(), c.five_min(), cfg, ledger,
                       one_hour=c.one_hour())
    finally:
        ledger.close()
    print(f"{len(results)} F2P candidates (margin>={cfg.min_margin_gp}gp, "
          f">={cfg.min_margin_pct}%, hourly vol>={cfg.min_hourly_volume}, "
          f"order>={cfg.min_order_value_gp:,}gp, "
          f">={cfg.min_profit_per_slot_hour_gp:,.0f}gp/slot-h)")
    for r in results[: args.limit]:
        print(f"  {r.name:35s} buy={r.buy_price:>9,} sell={r.sell_price:>9,} "
              f"margin={r.margin:>8,} ({r.margin_pct:.1f}%) vol/h={r.hourly_volume:>7,} "
              f"limit={r.buy_limit} rem={r.remaining_limit}")
        print(f"    slots: qty<={r.achievable_qty:,} value={r.order_value_gp:>10,}gp "
              f"proj_profit={r.projected_profit_gp:>9,}gp eta={r.cycle_eta_h:.1f}h "
              f"profit/slot-h={r.profit_per_slot_hour_gp:,.0f}gp "
              f"(buyflow={r.low_vol_h:,}/h sellflow={r.high_vol_h:,}/h)")


def cmd_stats(cfg: Config, args) -> None:
    """Reflection snapshot: run at every session wrap. Flags slot-wasting
    small orders and summarizes recorded fills; cadence in
    docs/trading-strategy.md ('Reflection cadence')."""
    from .ledger import Ledger
    ledger = Ledger(cfg.db_path)
    try:
        r = ledger.reflection(cfg.min_order_value_gp)
    finally:
        ledger.close()
    import datetime
    last = (datetime.datetime.fromtimestamp(r["last_activity_ts"]).isoformat(sep=" ", timespec="minutes")
            if r["last_activity_ts"] else "never")
    print(f"offers: {r['offers_total']} (buy={r['offers_by_side']['buy']}, "
          f"sell={r['offers_by_side']['sell']})  last activity: {last}")
    print(f"recorded buy fills: {len(r['buys_recorded'])} item(s), "
          f"{sum(b['gp_spent'] or 0 for b in r['buys_recorded']):,}gp spent")
    for b in r["buys_recorded"]:
        print(f"  buys item_id={b['item_id']}: qty={b['qty']} gp={b['gp_spent']:,} fills={b['fills']}")
    print(f"SMALL ORDERS tying up slots (<{cfg.min_order_value_gp:,}gp): {len(r['small_orders'])}")
    for o in r["small_orders"]:
        print(f"  !! {o['side']} item_id={o['item_id']} qty={o['qty']} x {o['price']}gp = {o['value_gp']:,}gp")
    print("REFLECT: (1) any slot still holding a small/slow order? abort+collect it. "
          "(2) queue-share/ETA assumptions vs actual fills? adjust config. "
          "(3) anything confirmed but never recorded/colllected? reconcile before trading.")


def cmd_checkin(cfg: Config, args) -> None:
    """Reflection check-in: capture slot progress (no mouse), record a
    checkpoint per usable slot, and compare the observed fill rate with
    the previous checkpoint. Stalled slots (rate ~0) are flagged for
    abort/reprice review instead of silently clogging a slot."""
    from .ledger import Ledger
    ledger = Ledger(cfg.db_path)
    client = GEClient(cfg)
    try:
        if not client.open():
            print("checkin: RuneLite window not found - recorded nothing")
            return
        frame = client.capture.grab()
        state = client.detect(frame)[0]
        print(f"checkin: state={state.value}")
        if state.value != "ge_open":
            print("checkin: not on GE slot list (logged out? run relogin); recorded nothing")
            return
        import time as _t
        now = int(_t.time())
        for slot in (0, 1, 2):
            p = client.slot_progress(frame, slot)
            done = client.slot_complete(frame, slot)
            prev = ledger.last_checkpoint(slot)
            line = f"  slot {slot}: progress={p:.0%}" + (" COMPLETE(green)" if done else "")
            if prev and prev[1] < 0.15:
                line += "  (prev checkpoint <=15% = empty-slot baseline noise; no rate yet)"
                prev = None
            if prev and now > prev[0] and not client.find_empty_slots(frame).__contains__(slot):
                rate = (p - prev[1]) / ((now - prev[0]) / 3600)  # fraction per hour
                if p > prev[1] and rate > 0:
                    eta = (1.0 - p) / rate
                    line += f"  rate={rate:.0%}/h -> ~{eta:.1f}h to fill (observed, not model)"
                elif p == prev[1] and p > 0:
                    line += "  !! STALLED at same progress - review abort/reprice"
            print(line)
            ledger.record_checkpoint(slot, p, done, ts=now)
    finally:
        ledger.close()
        client.close()


def cmd_state(cfg: Config, args) -> None:
    """Exact game state from the GE Bridge plugin (offers, fills,
    inventory coins) — no vision, no mouse. Falls back to reporting
    the laggy RuneLite-config reader when the plugin file is absent."""
    from . import plugin_state as ps
    st = ps.read_ge_bridge_state()
    if st is None:
        print("GE Bridge: no state file yet (plugin not installed/enabled?)")
        print("RuneLite-config offers (laggy):", ps.read_offers()[:3])
        return
    print(f"GE Bridge state @ {st.get('timestampIso')} loggedIn={st.get('loggedIn')} "
          f"coins={ps.ge_bridge_inventory_coins(st):,}")
    offers = st.get("grandExchange", {}).get("offers", {})
    for slot in ("0", "1", "2"):
        o = offers.get(slot, {})
        print(f"  slot {slot}: {o.get('state')} {o.get('itemName')} "
              f"@{o.get('listedPrice')} filled {o.get('completedQuantity')}/"
              f"{o.get('totalQuantity')} spent={o.get('spent')}")
    print("recent events:")
    for ev in ps.ge_bridge_events()[-args.limit:]:
        print(f"  {ev.get('ts')} {ev.get('type')} slot={ev.get('slot')} "
              f"{ev.get('item')} done={ev.get('done')} qty={ev.get('qty')} gp={ev.get('gp')}")


def cmd_capture(cfg: Config, args) -> None:
    from .capture import ScreenCapture, find_window
    import cv2
    rect = tuple(args.region) if args.region else (cfg.capture_region or find_window(cfg.window_title_contains))
    if rect is None:
        raise SystemExit(f"No window containing {cfg.window_title_contains!r} found; pass --region L T W H")
    cap = ScreenCapture(tuple(rect))
    try:
        frame = cap.grab()
    finally:
        cap.close()
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(out), frame)
    print(f"saved {frame.shape[1]}x{frame.shape[0]} -> {out}")


def cmd_probe(cfg: Config, args) -> None:
    client = GEClient(cfg)
    if client.open():
        try:
            client.probe_once()
        finally:
            client.close()


def cmd_buy(cfg: Config, args) -> None:
    if args.qty * args.price < cfg.min_order_value_gp:
        raise SystemExit(f"order value {args.qty * args.price:,}gp < slot floor "
                         f"{cfg.min_order_value_gp:,}gp - refusing to tie up a slot on a small order")
    icon_file = None
    if args.item_id is not None:
        from .prices import PricesClient
        m = PricesClient(cfg.prices_base, cfg.user_agent).mapping().get(args.item_id)
        if m is None or m.members:
            raise SystemExit("buy requires a known F2P item")
        icon_file = m.icon if m else None
        if icon_file:
            print(f"item_id {args.item_id} = {m.name}, icon={icon_file}")
    client = GEClient(cfg)
    if not client.open():
        return
    try:
        state = client.setup_buy_offer(args.item, args.qty, args.price,
                                       slot_index=args.slot,
                                       result_index=args.result,
                                       confirm=args.confirm,
                                       item_id=args.item_id,
                                       icon_file=icon_file)
        print(f"final state={state.value}")
    finally:
        client.close()


def cmd_sell(cfg: Config, args) -> None:
    client = GEClient(cfg)
    if not client.open():
        return
    try:
        state = client.setup_sell_offer(args.inv, args.qty, args.price,
                                        slot_index=args.slot,
                                        confirm=args.confirm,
                                        item_id=args.item_id,
                                        sell_all=not args.typed_qty)
        print(f"final state={state.value}")
    finally:
        client.close()


def cmd_flip(cfg: Config, args) -> None:
    from .prices import PricesClient
    m = PricesClient(cfg.prices_base, cfg.user_agent).mapping().get(args.item_id)
    if m is None:
        raise SystemExit(f"item id {args.item_id} not in mapping")
    if m.members:
        raise SystemExit("flip requires an F2P item")
    print(f"flip target: {m.name} (id={m.id}, icon={m.icon}, limit={m.limit})")
    total = args.qty * args.buy_price
    if total > cfg.capital_gp:
        raise SystemExit(f"order total {total:,}gp exceeds capital cap {cfg.capital_gp:,}gp")
    if total < cfg.min_order_value_gp:
        raise SystemExit(f"order total {total:,}gp < slot floor {cfg.min_order_value_gp:,}gp "
                         "- refusing to tie up a slot on a small order")
    client = GEClient(cfg)
    if not client.open():
        return
    try:
        result = client.flip_cycle(m.name, args.qty, args.buy_price,
                                   args.sell_price, item_id=m.id,
                                   icon_file=m.icon, slot_index=args.slot,
                                   fill_timeout_s=args.fill_timeout)
        print("flip result:", result)
    finally:
        client.close()


def cmd_trade(cfg: Config, args) -> None:
    """Standalone supervised loop: GE Bridge state -> collect/sell legs ->
    ranked buys into empty slots. Dry-run unless --live. PIN (if the pad
    appears) comes from the --pin-env env var, never from config/argv."""
    from .supervisor import Supervisor
    client = GEClient(cfg)
    if not client.open():
        return
    try:
        sup = Supervisor(cfg, client, poll_s=args.poll_seconds, pin_env=args.pin_env,
                         allow_overnight=args.overnight)
        sup.run(iterations=1 if args.once else args.iterations)
    finally:
        client.close()


def cmd_relist(cfg: Config, args) -> None:
    """Generic action: abort a partially-filled buy's unfilled remainder,
    collect the filled units, and relist them for sale (All qty)."""
    from .supervisor import Supervisor
    client = GEClient(cfg)
    if not client.open():
        return
    try:
        sup = Supervisor(cfg, client)
        try:
            print(sup.abort_remaining_and_sell(args.slot, sell_price=args.price))
        finally:
            sup.ledger.close()
    finally:
        client.close()


def cmd_reprice(cfg: Config, args) -> None:
    """Generic action: edit an open offer's price (pencil flow)."""
    client = GEClient(cfg)
    if not client.open():
        return
    try:
        state = client.edit_offer_price(args.slot, args.price)
        print(f"reprice slot {args.slot} -> {args.price:,}gp: final state={state.value}")
    finally:
        client.close()


def cmd_abort(cfg: Config, args) -> None:
    """Generic action: abort an offer, collecting items/refund to
    inventory. Frees the slot; held stacks can be relisted later."""
    client = GEClient(cfg)
    if not client.open():
        return
    try:
        state = client.abort_offer(args.slot)
        print(f"abort slot {args.slot}: final state={state.value}")
    finally:
        client.close()


def cmd_run(cfg: Config, args) -> None:
    client = GEClient(cfg)
    if not client.open():
        return
    try:
        client.run_loop(iterations=args.iterations)
    finally:
        client.close()


def main() -> None:
    ap = argparse.ArgumentParser(prog="flipper")
    ap.add_argument("--title", default=None, help="window title substring (default: RuneLite)")
    ap.add_argument("--dry-run", dest="dry_run", action="store_true", default=None)
    ap.add_argument("--live", dest="dry_run", action="store_false", help="actually send mouse/keyboard input")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("prices", "rank"):
        p = sub.add_parser(name); p.add_argument("--limit", type=int, default=20)
    sub.add_parser("stats")
    sub.add_parser("checkin")
    p = sub.add_parser("state"); p.add_argument("--limit", type=int, default=8,
                                                 help="recent GE Bridge events to show")
    p = sub.add_parser("capture"); p.add_argument("--out", default="flipper/debug/frame.png")
    p.add_argument("--region", nargs=4, type=int, metavar=("L", "T", "W", "H"))
    p = sub.add_parser("probe")
    p = sub.add_parser("run"); p.add_argument("--iterations", type=int, default=None)
    p = sub.add_parser("trade", help="supervised standalone loop (dry-run unless --live)")
    p.add_argument("--iterations", type=int, default=None, help="cycles to run (default: forever)")
    p.add_argument("--once", action="store_true", help="single cycle then exit")
    p.add_argument("--poll-seconds", type=float, default=15.0, help="seconds between cycles")
    p.add_argument("--pin-env", default="OSRS_GE_PIN", help="env var holding the GE PIN (never stored)")
    p.add_argument("--overnight", action="store_true", help="allow deep-lowball overnight parks in leftover slots")
    p = sub.add_parser("relist", help="abort a partial buy's remainder, collect fills, relist at sell price")
    p.add_argument("--slot", type=int, choices=range(3), required=True)
    p.add_argument("--price", type=int, default=None, help="sell price (default: fresh wiki high)")
    p = sub.add_parser("reprice", help="edit an open offer's price")
    p.add_argument("--slot", type=int, choices=range(3), required=True)
    p.add_argument("--price", type=int, required=True)
    p = sub.add_parser("abort", help="abort an offer; items/refund collected to inventory")
    p.add_argument("--slot", type=int, choices=range(3), required=True)
    p = sub.add_parser("buy")
    p.add_argument("--item", required=True, help="search text, e.g. bones")
    p.add_argument("--qty", type=int, required=True)
    p.add_argument("--price", type=int, required=True, help="price per item")
    p.add_argument("--slot", type=int, choices=range(3), default=0, help="empty F2P slot")
    p.add_argument("--result", type=int, default=0, help="search result cell 0-5")
    p.add_argument("--confirm", action="store_true", help="actually click Confirm (default: stop before it)")
    p.add_argument("--item-id", type=int, default=None, help="wiki item id for icon verification and offer log")
    p = sub.add_parser("sell")
    p.add_argument("--inv", type=int, required=True, help="inventory slot index (0=top-left, row-major)")
    p.add_argument("--qty", type=int, required=True)
    p.add_argument("--price", type=int, required=True, help="price per item")
    p.add_argument("--slot", type=int, choices=range(3), default=0, help="direct sell lets GE choose the slot")
    p.add_argument("--confirm", action="store_true", help="actually click Confirm (default: stop before it)")
    p.add_argument("--item-id", type=int, default=None, help="wiki item id, for ledger offer log")
    p.add_argument("--all", action="store_true", help="full-stack qty via the All button (now the default; kept for compatibility)")
    p.add_argument("--typed-qty", action="store_true", help="type --qty instead of clicking All (exact partial quantities only)")
    p = sub.add_parser("flip")
    p.add_argument("--item-id", type=int, required=True)
    p.add_argument("--qty", type=int, required=True)
    p.add_argument("--buy-price", type=int, required=True)
    p.add_argument("--sell-price", type=int, required=True)
    p.add_argument("--slot", type=int, choices=range(3), default=None, help="GE slot 0-2 (default: first empty usable)")
    p.add_argument("--fill-timeout", type=float, default=1800.0, help="seconds to wait for each fill")
    args = ap.parse_args()

    cfg = _cfg(args)
    dispatch = {"prices": cmd_prices, "rank": cmd_rank, "stats": cmd_stats,
                "checkin": cmd_checkin, "state": cmd_state, "capture": cmd_capture,
                "probe": cmd_probe, "run": cmd_run, "trade": cmd_trade, "relist": cmd_relist,
                "reprice": cmd_reprice, "abort": cmd_abort, "buy": cmd_buy, "sell": cmd_sell,
                "flip": cmd_flip}
    dispatch[args.cmd](cfg, args)


if __name__ == "__main__":
    main()
