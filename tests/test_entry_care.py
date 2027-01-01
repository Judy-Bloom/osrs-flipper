"""Entry-care settings (2026-12-24): awake margin 2.5%, per-item cap
1M, falling-high guard config.  Offline, temp/in-memory only."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from flipper.config import Config  # noqa: E402
from test_strategy import make_bucket, make_latest, make_mapping, run_rank  # noqa: E402


class EntryCareDefaultsTest(unittest.TestCase):
    def test_defaults(self):
        cfg = Config()
        self.assertEqual(cfg.min_margin_pct_awake, 2.0)
        self.assertEqual(cfg.per_item_cap_gp, 1_000_000)
        self.assertEqual(cfg.per_item_cap_frac, 0.25)
        # max_item_price is the unrelated unit-price filter: unchanged.
        self.assertEqual(cfg.max_item_price, 2_000_000)
        # Falling-high guard measured unclean -> disabled by default.
        self.assertEqual(cfg.max_drop_vs_recent_avg_h_pct, 0.0)

    def test_explicit_overrides_respected(self):
        cfg = Config()
        cfg.min_margin_pct_awake = 2.0
        cfg.per_item_cap_gp = 2_000_000
        self.assertEqual(cfg.min_margin_pct_awake, 2.0)
        self.assertEqual(cfg.per_item_cap_gp, 2_000_000)


class EntryCareRankCapTest(unittest.TestCase):
    def test_1m_cap_binds_in_rank(self):
        # Cheap high-volume item, equity 14M: order value <= 1,000,000.
        cfg = Config()
        got = run_rank(
            cfg=cfg,
            mapping=make_mapping(value=560, item_id=1),
            latest=make_latest(high=565, low=500, item_id=1),
            one_hour=make_bucket(avg_high=565, avg_low=500,
                                  high_vol=100000, low_vol=100000, item_id=1),
            equity=14_000_000, inventory_cash=14_000_000)
        self.assertEqual(len(got), 1, got)
        self.assertLessEqual(got[0].order_value_gp, 1_000_000)
        # With the old 2M cap the same fixture orders more (cap binds).
        cfg2 = Config()
        cfg2.per_item_cap_gp = 2_000_000
        got2 = run_rank(
            cfg=cfg2,
            mapping=make_mapping(value=560, item_id=1),
            latest=make_latest(high=565, low=500, item_id=1),
            one_hour=make_bucket(avg_high=565, avg_low=500,
                                  high_vol=100000, low_vol=100000, item_id=1),
            equity=14_000_000, inventory_cash=14_000_000)
        self.assertEqual(len(got2), 1, got2)
        self.assertGreater(got2[0].order_value_gp, got[0].order_value_gp)

    def test_falling_high_guard_blocks_only_when_enabled(self):
        # H=550 vs avg_high=565: drop 2.65% (>2% guard).  Existing
        # drift_down (3%) does not reject it; the explicit guard does.
        base = dict(
            mapping=make_mapping(value=565, item_id=1),
            latest=make_latest(high=550, low=500, item_id=1),
            one_hour=make_bucket(avg_high=565, avg_low=500,
                                  high_vol=100000, low_vol=100000, item_id=1),
            equity=14_000_000, inventory_cash=14_000_000)
        cfg_off = Config()
        self.assertEqual(len(run_rank(cfg=cfg_off, **base)), 1)
        cfg_on = Config()
        cfg_on.max_drop_vs_recent_avg_h_pct = 2.0
        cfg_on.min_margin_pct_awake = 2.0  # keep margin math generous
        self.assertEqual(run_rank(cfg=cfg_on, **base), [])


if __name__ == "__main__":
    unittest.main()
