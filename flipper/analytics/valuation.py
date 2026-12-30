"""Mark-to-market valuation of bot-owned tracked open lots.

Two explicit values per lot (both net of GE tax via
``flipper.economics.net``):

(a) **Expected passive-exit value** at a realistic passive sell price:
    ``norm(min(H-1, fresh 5m avg_high))`` when both exist (the same
    realistic-price cap the strategy uses for held lots), else
    ``norm(H-1)``, else ``norm(fresh 5m avg_high)``.
    "Fresh" 5m means the bucket timestamp is within
    ``FIVE_MIN_FRESH_S`` (900s, the documented entry guard window) of
    ``now``; a quote with no bucket timestamp is used as supplied by
    the caller (freshness then unknown, caller asserts).

(b) **Stress / low-side liquidation value** at the current ``low``,
    net of tax.  This is a downside scenario bound only.  It is NEVER
    an automatic sell instruction: strategy §8.2 forbids flattening
    tracked lots at the bid / below after-tax breakeven, and this
    module takes no trading action.

Scope honesty:
- Only ledger-tracked lots (``qty_remaining > 0``) are valued.
  Manual/pre-existing inventory sharing an item ID is invisible to
  the ledger and excluded (not derivable).
- Open buy escrow (cash reserved on unfilled buy offers) is reported
  separately by ``loading.open_buy_escrow`` and is NOT part of the
  lot values -- counting both escrow and the lots it could buy would
  double count.
- Uncollected sell proceeds are captured exactly once through
  cumulative realized PnL in the snapshot worth proxy (see
  ``snapshots.py``); they are not added again here.
- Lots with no usable quote contribute basis to carry totals but no
  expected/stress value; they are counted as unquoted.
"""
from __future__ import annotations

from ..economics import net as econ_net
from ..economics import norm as econ_norm
from .loading import open_lots
from .models import MarketQuote, OpenLotValuation

FIVE_MIN_FRESH_S = 900


def _fresh_avg_high(quote: MarketQuote, now: int | None):
    if quote is None or quote.avg_high_5m is None:
        return None
    if quote.avg_high_5m_ts is not None and now is not None:
        if int(now) - int(quote.avg_high_5m_ts) > FIVE_MIN_FRESH_S:
            return None
        if int(quote.avg_high_5m_ts) > int(now) + FIVE_MIN_FRESH_S:
            return None  # future bucket: not credible evidence
    try:
        v = int(quote.avg_high_5m)
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


def expected_passive_price(quote: MarketQuote | None, now: int | None = None):
    """Realistic passive sell price, or None with no high-side evidence."""
    if quote is None:
        return None
    candidates = []
    if quote.high is not None and int(quote.high) > 0:
        candidates.append(int(quote.high) - 1)
    avg = _fresh_avg_high(quote, now)
    if avg is not None:
        candidates.append(avg)
    if not candidates:
        return None
    price = min(candidates)
    if price <= 0:
        return None
    return econ_norm(quote.item_id, price)


def value_lot(lot, quote: MarketQuote | None, now: int | None = None) -> OpenLotValuation:
    qty = int(lot.qty_remaining or 0)
    basis = lot.basis_remaining
    v = OpenLotValuation(
        lot_id=lot.id, item_id=lot.item_id, account=lot.account,
        qty_remaining=qty, unit_cost=lot.unit_cost,
        basis_remaining=basis, opened_ts=lot.opened_ts,
        age_h=((float(now - int(lot.opened_ts)) / 3600.0)
               if (now is not None and lot.opened_ts is not None
                   and int(now) >= int(lot.opened_ts)) else None))
    if quote is None:
        v.quote_status = "missing_quote"
        return v
    exp_price = expected_passive_price(quote, now)
    if exp_price is not None:
        v.expected_price = int(exp_price)
        v.expected_net_value = qty * econ_net(lot.item_id, int(exp_price))
        if basis is not None:
            v.expected_unrealized = float(v.expected_net_value) - float(basis)
    if quote.low is not None and int(quote.low) > 0:
        v.stress_price = int(quote.low)
        v.stress_net_value = qty * econ_net(lot.item_id, int(quote.low))
        if basis is not None:
            v.stress_unrealized = float(v.stress_net_value) - float(basis)
    if exp_price is None and v.stress_price is None:
        v.quote_status = "missing_prices"
    elif exp_price is None:
        v.quote_status = "missing_high"  # stress-only evidence
    elif v.stress_price is None:
        v.quote_status = "missing_low"
    else:
        v.quote_status = "ok"
    return v


def value_open_lots(data, quotes: dict | None, now: int | None = None) -> dict:
    """Value every tracked open lot.  ``quotes`` maps item_id ->
    MarketQuote (injected; the core never fetches)."""
    quotes = quotes or {}
    lots, probe_excluded = open_lots(data)
    valuations = []
    for lot in lots:
        q = quotes.get(lot.item_id)
        if q is None and lot.item_id is not None:
            q = quotes.get(int(lot.item_id))
        valuations.append(value_lot(lot, q, now=now))

    def _sum(attr):
        vals = [getattr(v, attr) for v in valuations
                if getattr(v, attr) is not None]
        return sum(vals) if vals else None

    basis_vals = [v.basis_remaining for v in valuations
                  if v.basis_remaining is not None]
    return {
        "valuations": valuations,
        "open_lot_count": len(valuations),
        "probe_lots_excluded": probe_excluded,
        "open_qty": sum(v.qty_remaining for v in valuations),
        "open_basis_gp": float(sum(basis_vals)) if basis_vals else None,
        "basis_unknown_lots": sum(1 for v in valuations
                                   if v.basis_remaining is None),
        "expected_net_value_gp": _sum("expected_net_value"),
        "stress_net_value_gp": _sum("stress_net_value"),
        "expected_unrealized_gp": _sum("expected_unrealized"),
        "stress_unrealized_gp": _sum("stress_unrealized"),
        "unquoted_lots": sum(1 for v in valuations
                              if v.expected_net_value is None
                              and v.stress_net_value is None),
        "partially_quoted_lots": sum(
            1 for v in valuations
            if (v.expected_net_value is None) != (v.stress_net_value is None)),
        # Per-item carry (tracked lots only).
        "per_item_basis": _per_item_basis(valuations),
    }


def _per_item_basis(valuations) -> list:
    by: dict = {}
    for v in valuations:
        row = by.setdefault(v.item_id, {
            "item_id": v.item_id, "lots": 0, "qty_remaining": 0,
            "basis_gp": 0.0, "basis_unknown": False,
            "expected_net_value_gp": 0, "stress_net_value_gp": 0,
            "expected_known": False, "stress_known": False})
        row["lots"] += 1
        row["qty_remaining"] += int(v.qty_remaining or 0)
        if v.basis_remaining is None:
            row["basis_unknown"] = True
        else:
            row["basis_gp"] += float(v.basis_remaining)
        if v.expected_net_value is not None:
            row["expected_net_value_gp"] += int(v.expected_net_value)
            row["expected_known"] = True
        if v.stress_net_value is not None:
            row["stress_net_value_gp"] += int(v.stress_net_value)
            row["stress_known"] = True
    out = []
    for row in by.values():
        if not row["expected_known"]:
            row["expected_net_value_gp"] = None
        if not row["stress_known"]:
            row["stress_net_value_gp"] = None
        out.append(row)
    return sorted(out, key=lambda r: (-(r["basis_gp"] or 0), str(r["item_id"])))
