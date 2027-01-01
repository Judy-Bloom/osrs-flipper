# Shadow wider-basket gate experiment (2026-12-30)

Status: **shadow only** — no live config/ranking/order behaviour changed.

## Question

Why does the full F2P universe (821 eligible items) keep producing the same
small basket, and which single hard gate offers the best wider-basket upside
if relaxed?

## Method

- Fetched fresh live bulk data from the prices API (mapping / latest / 1h /
  5m / 3 published 5m buckets) at 22:51 and then three samples at 22:54,
  22:56 and 22:59 local.
- Ran `flipper.strategy.rank` in awake mode with live config defaults and a
  read-only copy of the live ledger, then re-ran one-gate-at-a-time variants
  (no network per-item loops during ranking).
- Checked every newly admitted item's latest quote against the live
  per-item `/timeseries` fill-evidence gate (`Supervisor._timeseries_fill_ok`).

## Results (3 fresh snapshots)

| Scenario | Avg candidates | Avg top-3 projected profit | Avg top-3 gp/slot-hour |
|---|---:|---:|---:|
| Baseline (live) | 4.3 | 43,020 | 22,456 |
| **Awake margin floor 2.5% -> 2.0%** | **5.7 (+32%)** | **54,090 (+26%)** | **30,145 (+34%)** |
| Awake margin floor 2.5% -> 1.5% | 5.0 | 49,087 | 32,349 |
| Min order value 100k -> 50k | 6.0 | 45,420 | 23,810 |
| Margin 2.0% + order value 50k | 7.3 | 54,090 | 30,145 |
| Freshness 15m -> 30m / 60m | 4.3 | 43,020 | 22,456 |
| Volume 100/500 -> 50/250 | 4.3 | 43,020 | 22,456 |
| Min gp/slot-hour 2k -> 1k | 4.3 | 43,020 | 22,456 |

The earlier 22:51 snapshot showed the same ordering: baseline 3 candidates
(20.8k top-3 gp/slot-hour) vs margin 2.0% 6 candidates (29.3k gp/slot-hour).
Freshness, volume, ROI floor, ETA and gp/slot-hour floor added no candidates
in these snapshots.

### Items admitted by margin 2.0%

- **Mithril ore** — every fresh sample; buy 126 / sell 131; 2.38% margin;
  15,000 gp projected profit; 9,750 gp/slot-hour; ~174k/h volume.
- **Nature rune** — sample 2; buy 135 / sell 140; 2.22% margin; 22,200 gp
  projected profit; 13,500 gp/slot-hour; ~1.7M/h volume.
- Earlier 22:51 snapshot also admitted **Rune warhammer** (2.24% margin,
  9,502 gp/slot-hour) and **Raw swordfish** (2.19% margin, 4,510 gp/slot-hour).

All admitted items above passed the live `/timeseries` fill-evidence gate
(`ok=True`).

### Why not the other gates?

- **Order value 100k -> 50k** admits cheap high-margin items (Bucket, Garlic,
  Steel nails) but adds almost no top-3 profit/gp-hour and re-introduces
  small-ticket order clutter/stack pressure.
- **Freshness / volume / ROI / profit-rate floors** were not binding in any
  sampled window; loosening them adds risk without current upside.
- **Margin 1.5%** can add Ruby/Steel bar with high modelled gp-hour, but has a
  much thinner cushion and did not beat the 2.0% basket consistently in
  candidate breadth/profit.

## Recommendation

Use **awake margin floor `min_margin_pct_awake` 2.5% -> 2.0%** as the single
experimental lever (restores the pre-2026-12-24 threshold; 2 gp minimum,
liquidity/volume/price-shape/timeseries/order-value gates unchanged).

Next step: approved supervised live canary deployed 2026-12-30 23:15 with
`min_margin_pct_awake = 2.0` (config.json unchanged; default in
`flipper/config.py`). Monitor fill rate, stale-offer stalls and realized
margin on the newly admitted items; revert if the canary degrades.
