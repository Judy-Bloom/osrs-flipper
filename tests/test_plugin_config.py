"""Offline regression tests for config hardening (review #10/#1) and
GE Bridge plugin-state trust/cash semantics (review #1/#9, C1).

Everything uses tempfile directories and monkeypatched module
constants -- never the real config.json, GE Bridge dir, or live input.
Run: flipper\\.venv\\Scripts\\python.exe -m unittest tests.test_plugin_config -v
"""
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from flipper.config import Config
from flipper import plugin_state as ps


def fresh_state(**overrides):
    """A trusted, fresh GE Bridge state (real 0.9.3 schema)."""
    now_ms = int(time.time() * 1000)
    state = {
        "schema": 1,
        "version": "ge-bridge 0.9.3",
        "timestamp": now_ms,               # epoch ms
        "timestampIso": "2026-12-24T22:45:09.223Z",
        "heartbeatSeconds": 30,
        "loggedIn": True,
        "gameState": "LOGGED_IN",
        "inventoryLoaded": True,
        "accountHash": "1740219138364663650",  # numeric string in real Bridge
        "rsn": "shrewd jude",
        "health": {"since": "2026-12-24T22:11:07.020Z", "eventsWritten": 45,
                   "writeFailures": 0, "readFailures": 0, "anomalies": 0,
                   "reconcileFixes": 3, "overflowed": 0, "pending": 0},
        "grandExchange": {"loaded": True, "activeCount": 0, "offers": {}},
        "inventory": {"loaded": True, "itemCount": 1, "value": 0,
                      "items": {"0": {"slot": 0, "id": 527, "name": "Bones",
                                      "quantity": 10, "price": 45, "value": 450}}},
    }
    state.update(overrides)
    return state


def write_bridge(root: Path, account: str, state=None, event_lines=None,
                 archives=None):
    d = root / account
    d.mkdir(parents=True, exist_ok=True)
    if state is not None:
        (d / "state.json").write_text(json.dumps(state), encoding="utf-8")
    if event_lines is not None:
        (d / "events.jsonl").write_text("\n".join(event_lines) + "\n", encoding="utf-8")
    for name, lines in (archives or {}).items():
        (d / name).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return d


class InventoryCoinsTest(unittest.TestCase):
    def setUp(self):
        # ge_bridge_inventory_coins(None) falls back to reading Bridge
        # state; point GE_BRIDGE_DIR at an empty temp dir so the None
        # case exercises "unavailable", never the real account dir.
        self._tmp = tempfile.TemporaryDirectory()
        self._patch = mock.patch.object(ps, "GE_BRIDGE_DIR", Path(self._tmp.name) / "nope")
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        self._tmp.cleanup()

    def test_loaded_inventory_no_coin_stack_returns_zero_int(self):
        self.assertEqual(ps.ge_bridge_inventory_coins(fresh_state()), 0)
        self.assertIsInstance(ps.ge_bridge_inventory_coins(fresh_state()), int)

    def test_empty_loaded_inventory_returns_zero(self):
        s = fresh_state(inventory={"loaded": True, "items": {}})
        self.assertEqual(ps.ge_bridge_inventory_coins(s), 0)

    def test_coins_and_platinum(self):
        s = fresh_state()
        s["inventory"]["items"]["27"] = {"slot": 27, "id": 995, "quantity": 123,
                                         "price": 1, "value": 123}
        s["inventory"]["items"]["28"] = {"slot": 28, "id": 13277, "quantity": 2,
                                         "price": 1000, "value": 2000}
        self.assertEqual(ps.ge_bridge_inventory_coins(s), 123 + 2000)

    def test_unloaded_returns_none(self):
        cases = [
            None,
            {},
            fresh_state(inventoryLoaded=False),
            fresh_state(inventory={"loaded": False, "items": {}}),
            fresh_state(inventory={"loaded": True}),              # items missing
            {k: v for k, v in fresh_state().items() if k != "inventory"},
        ]
        for s in cases:
            with self.subTest(state=repr(s)[:80]):
                self.assertIsNone(ps.ge_bridge_inventory_coins(s))


class BridgeTrustTest(unittest.TestCase):
    def test_happy_path_trusted(self):
        self.assertEqual(ps.bridge_trust_errors(fresh_state()), [])

    def test_none_and_empty_untrusted(self):
        self.assertTrue(ps.bridge_trust_errors(None))
        self.assertTrue(ps.bridge_trust_errors({}))

    def test_stale_timestamp_rejected_ms_and_s(self):
        s = fresh_state(timestamp=int(time.time() * 1000) - 3600_000)  # ms, 1h old
        self.assertTrue(any("stale" in e for e in ps.bridge_trust_errors(s)))
        s_s = fresh_state(timestamp=int(time.time()) - 3600)           # seconds
        self.assertTrue(any("stale" in e for e in ps.bridge_trust_errors(s_s)))

    def test_fresh_timestamp_in_seconds_accepted(self):
        s = fresh_state(timestamp=int(time.time()))
        self.assertEqual(ps.bridge_trust_errors(s), [])

    def test_logged_out_rejected_unless_allowed(self):
        s = fresh_state(loggedIn=False, gameState="LOGIN_SCREEN")
        errs = ps.bridge_trust_errors(s)
        self.assertTrue(any("logged" in e.lower() for e in errs))
        self.assertTrue(any("LOGGED_IN" in e for e in errs))
        errs_ok = ps.bridge_trust_errors(s, allow_logged_out=True)
        self.assertFalse(any("logged" in e.lower() or "LOGGED_IN" in e for e in errs_ok))

    def test_unloaded_inventory_and_ge_rejected(self):
        s = fresh_state(inventoryLoaded=False)
        self.assertTrue(ps.bridge_trust_errors(s))
        s2 = fresh_state(grandExchange={"loaded": False, "offers": {}})
        self.assertTrue(any("grandExchange" in e for e in ps.bridge_trust_errors(s2)))
        self.assertEqual(ps.bridge_trust_errors(s2, require_ge_loaded=False)
                         and [e for e in ps.bridge_trust_errors(s2, require_ge_loaded=False)
                              if "grandExchange" in e], [])

    def test_wrong_account_rejected_int_and_str(self):
        s = fresh_state()
        for want in (12345, "12345"):
            errs = ps.bridge_trust_errors(s, expected_account_hash=want)
            self.assertTrue(any("accountHash" in e for e in errs))
        self.assertEqual(
            ps.bridge_trust_errors(s, expected_account_hash=1740219138364663650), [])
        self.assertEqual(
            ps.bridge_trust_errors(s, expected_account_hash="1740219138364663650"), [])

    def test_wrong_rsn_rejected_case_insensitive(self):
        s = fresh_state()
        self.assertTrue(ps.bridge_trust_errors(s, expected_rsn="someone else"))
        self.assertEqual(ps.bridge_trust_errors(s, expected_rsn="Shrewd Jude"), [])

    def test_health_cumulative_nonzero_alone_not_rejected(self):
        s = fresh_state()
        s["health"].update(writeFailures=7, anomalies=3, overflowed=2)
        self.assertEqual(ps.bridge_trust_errors(s), [])

    def test_health_spike_vs_baseline_rejected(self):
        s = fresh_state()
        s["health"].update(writeFailures=8)
        base = dict(s["health"], writeFailures=7)
        errs = ps.bridge_trust_errors(s, baseline_health=base)
        self.assertTrue(any("writeFailures" in e for e in errs))

    def test_health_overflowed_true_and_pending_rejected(self):
        s = fresh_state()
        s["health"]["overflowed"] = True
        self.assertTrue(any("overflowed" in e for e in ps.bridge_trust_errors(s)))
        s2 = fresh_state()
        s2["health"]["pending"] = 2
        self.assertTrue(any("pending" in e for e in ps.bridge_trust_errors(s2)))


class BridgeReadTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg_patch = mock.patch.object(ps, "GE_BRIDGE_DIR", self.root / "ge-bridge")
        self.cfg_patch.start()
        ps.configure_bridge_account()

    def tearDown(self):
        ps.configure_bridge_account()
        self.cfg_patch.stop()
        self._tmp.cleanup()

    def test_missing_dir_returns_none_and_empty_events(self):
        self.assertIsNone(ps.read_ge_bridge_state())
        self.assertEqual(ps.ge_bridge_events(), [])

    def test_none_account_dir_errors_safe(self):
        # GE_BRIDGE_DIR exists but contains no account dirs, and a dir
        # whose state.json vanishes mid-scan (OSError) must not raise.
        (self.root / "ge-bridge").mkdir(parents=True)
        self.assertIsNone(ps.read_ge_bridge_state())
        d = write_bridge(self.root / "ge-bridge", "999", state=fresh_state())
        # state.json vanishes mid-scan: exists() still works (stat is
        # intact) but read_text raises OSError inside the read; the
        # reader must swallow it and return None (no raise), never a
        # partially-read/wrong-account dict.
        with mock.patch.object(Path, "read_text", side_effect=OSError("boom")):
            self.assertIsNone(ps.read_ge_bridge_state())  # no raise

    def test_pinned_hash_selects_only_matching_account(self):
        write_bridge(self.root / "ge-bridge", "111", state=fresh_state(accountHash="111", rsn="a"))
        write_bridge(self.root / "ge-bridge", "222", state=fresh_state(accountHash="222", rsn="b"))
        st = ps.read_ge_bridge_state(expected_account_hash=222)
        self.assertEqual(st["accountHash"], "222")
        self.assertIsNone(ps.read_ge_bridge_state(expected_account_hash=333))

    def test_configure_bridge_account_pins_reads_and_events(self):
        write_bridge(self.root / "ge-bridge", "111",
                     state=fresh_state(accountHash="111", rsn="a"),
                     event_lines=['{"t":1000,"type":"placed","slot":0}'])
        write_bridge(self.root / "ge-bridge", "222",
                     state=fresh_state(accountHash="222", rsn="b"),
                     event_lines=['{"t":2000,"type":"placed","slot":1}'])
        ps.configure_bridge_account(account_hash=111)
        self.assertEqual(ps.read_ge_bridge_state()["accountHash"], "111")
        evs = ps.ge_bridge_events()
        self.assertEqual([e["t"] for e in evs], [1000])

    def test_rotated_events_deduped_sorted_and_since_filtered(self):
        ev1 = '{"t":3000,"type":"fill","slot":0,"qty":1}'
        ev2 = '{"t":1000,"type":"placed","slot":0}'
        ev3 = '{"t":2000,"type":"fill","slot":0,"qty":2}'
        write_bridge(self.root / "ge-bridge", "111", state=fresh_state(accountHash="111"),
                     event_lines=[ev1, ev2, "not json at all", "", "[1,2]"],
                     archives={"events-2026-12-24.jsonl": [ev2, ev3, ev3]})
        evs = ps.ge_bridge_events()
        self.assertEqual([e["t"] for e in evs], [1000, 2000, 3000])
        evs_since = ps.ge_bridge_events(since_ms=2000)
        self.assertEqual([e["t"] for e in evs_since], [2000, 3000])

    def test_huge_corrupt_lines_skipped(self):
        huge = '{"t":1000,"type":"placed","pad":"' + "x" * (ps._EVENT_MAX_LINE_BYTES + 1) + '"}'
        write_bridge(self.root / "ge-bridge", "111", state=fresh_state(accountHash="111"),
                     event_lines=[huge, '{"t":4000,"type":"placed","slot":2}'])
        evs = ps.ge_bridge_events()
        self.assertEqual([e["t"] for e in evs], [4000])

    def test_unescape_unicode_bounds(self):
        self.assertEqual(ps._unescape(r"a\u0041b"), "aAb")
        # Truncated escape at EOF must not invent a character.
        self.assertEqual(ps._unescape(r"\u041"), "u041")


class ConfigLoadTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def load_data(self, data):
        p = self.dir / "config.json"
        p.write_text(json.dumps(data), encoding="utf-8")
        return Config.load(p)

    def test_happy_path_and_defaults(self):
        cfg = self.load_data({"min_margin_gp": 75, "expected_rsn": "shrewd jude",
                              "capture_region": [0, 0, 920, 640]})
        self.assertEqual(cfg.min_margin_gp, 75)
        self.assertTrue(cfg.dry_run)
        self.assertTrue(cfg.f2p_only)
        self.assertEqual(cfg.capture_region, (0, 0, 920, 640))
        # New spec fields/defaults present.
        self.assertEqual(cfg.placement_max_age_h, 0.25)
        self.assertEqual(cfg.placement_max_age_sleep_h, 6.0)
        self.assertEqual(cfg.min_profit_per_slot_hour_gp, 2_000.0)
        self.assertEqual(cfg.min_profit_per_slot_hour_sleep_gp, 1_000.0)
        self.assertEqual(cfg.min_e_roi_h, 0.008)
        self.assertEqual(cfg.min_e_roi_h_sleep, 0.0025)
        self.assertTrue(cfg.entry_five_low_flow_guard)
        self.assertEqual(cfg.entry_low_flow_vw_tol, 0.02)
        self.assertEqual(cfg.entry_low_flow_min_vol_15m, 20)
        self.assertTrue(cfg.entry_five_min_sell_guard)
        defaults = Config()
        self.assertEqual(defaults.min_order_value_gp, 100_000)
        self.assertEqual(defaults.held_relist_min_order_value_gp, 5_000)
        self.assertEqual(defaults.held_min_profit_buffer_gp, 1)
        self.assertEqual(defaults.min_margin_gp, 2)
        self.assertFalse(defaults.core_universe_enabled)
        self.assertTrue(defaults.auto_cancel_resting_offers)
        self.assertFalse(defaults.patient_sell_enabled)
        self.assertFalse(defaults.patient_bid_enabled)
        self.assertFalse(defaults.patient_bid_relaxed_enabled)
        self.assertEqual(cfg.min_cash_buffer_gp, 100_000)
        self.assertEqual(cfg.hourly_bucket_max_age_s, 14400)
        self.assertEqual(cfg.five_min_max_age_s, 600)
        self.assertEqual(cfg.pin_max_attempts, 2)
        self.assertEqual(cfg.max_reprice_per_offer, 1)
        self.assertIsNone(cfg.expected_account_hash)
        self.assertEqual(cfg.min_buffer_for_equity(10_000_000), 500_000)
        self.assertIs(cfg.enforce_stage_ramp, False)
        self.assertEqual(cfg.default_stage, 0)
        self.assertIs(cfg.allow_pin_glyph_fallback, False)

    def test_missing_file_gives_safe_defaults(self):
        cfg = Config.load(self.dir / "nope.json")
        self.assertTrue(cfg.dry_run)
        self.assertTrue(cfg.f2p_only)

    def test_dry_run_false_in_json_never_enables_input(self):
        cfg = self.load_data({"dry_run": False})
        self.assertIs(cfg.dry_run, True)

    def test_rejects_unsafe_values(self):
        bad = [
            {"f2p_only": False},
            {"cash_buffer_gp": 0},
            {"cash_buffer_gp": 99_999},
            {"min_cash_buffer_gp": 1_000},
            {"min_order_value_gp": -1},
            {"held_min_profit_buffer_gp": 0},
            {"min_margin_gp": -1},
            {"min_margin_pct": 0},
            {"min_margin_pct_awake": -2.0},
            {"placement_max_age_h": 0},
            {"session_break_max_s": 1},  # below default min 300
            {"capture_region": [0, 0, 0, 640]},
            {"capture_region": "920x640"},
            {"expected_account_hash": -5},
            {"max_consecutive_losses": 0},
        ]
        for data in bad:
            with self.subTest(data=data):
                with self.assertRaises(ValueError):
                    self.load_data(data)

    def test_rejects_wrong_types_unknown_keys_and_non_object(self):
        bad = [
            {"min_margin_gp": "75"},
            {"min_margin_gp": 75.5},
            {"min_margin_pct": "2"},
            {"f2p_only": 1},
            {"dry_run_is_not_a_field_either": True},
            {"not_a_config_field": 1},
        ]
        for data in bad:
            with self.subTest(data=data):
                with self.assertRaises(ValueError):
                    self.load_data(data)
        p = self.dir / "config.json"
        p.write_text(json.dumps([1, 2, 3]), encoding="utf-8")
        with self.assertRaises(ValueError):
            Config.load(p)
        p.write_text("{ not json", encoding="utf-8")
        with self.assertRaises(ValueError):
            Config.load(p)

    def test_expected_account_hash_digit_string_coerced(self):
        cfg = self.load_data({"expected_account_hash": "1740219138364663650"})
        self.assertEqual(cfg.expected_account_hash, 1740219138364663650)

    def test_stage_ramp_and_pin_glyph_json_overrides(self):
        cfg = self.load_data({"enforce_stage_ramp": True, "default_stage": 2,
                              "allow_pin_glyph_fallback": True})
        self.assertIs(cfg.enforce_stage_ramp, True)
        self.assertEqual(cfg.default_stage, 2)
        self.assertIs(cfg.allow_pin_glyph_fallback, True)
        self.assertTrue(cfg.dry_run)
        for stage in (0, 1, 3):
            with self.subTest(default_stage=stage):
                self.assertEqual(self.load_data({"default_stage": stage}).default_stage, stage)

    def test_stage_ramp_and_pin_glyph_reject_bad_types_and_ranges(self):
        bad = [
            {"enforce_stage_ramp": 1},
            {"enforce_stage_ramp": 0},
            {"enforce_stage_ramp": "true"},
            {"allow_pin_glyph_fallback": 1},
            {"allow_pin_glyph_fallback": 0},
            {"allow_pin_glyph_fallback": "false"},
            {"default_stage": True},
            {"default_stage": False},
            {"default_stage": 4},
            {"default_stage": -1},
            {"default_stage": 1.5},
            {"default_stage": "2"},
        ]
        for data in bad:
            with self.subTest(data=data):
                with self.assertRaises(ValueError):
                    self.load_data(data)

    def test_shape_filter_fields_defaults_and_json_overrides(self):
        cfg = self.load_data({})
        self.assertEqual(cfg.thin_spread_pct, 20.0)
        self.assertEqual(cfg.thin_spread_volume_awake, 2000)
        self.assertEqual(cfg.thin_spread_volume_sleep, 5000)
        self.assertEqual(cfg.print_spike_pct, 25.0)
        self.assertEqual(cfg.drift_down_pct, 3.0)
        cfg = self.load_data({
            "thin_spread_pct": 10, "thin_spread_volume_awake": 1500,
            "thin_spread_volume_sleep": 6000, "print_spike_pct": 30.0,
            "drift_down_pct": 2.5,
        })
        self.assertEqual(cfg.thin_spread_pct, 10.0)  # int coerced to float
        self.assertIsInstance(cfg.thin_spread_pct, float)
        self.assertEqual(cfg.thin_spread_volume_awake, 1500)
        self.assertEqual(cfg.thin_spread_volume_sleep, 6000)
        self.assertEqual(cfg.print_spike_pct, 30.0)
        self.assertEqual(cfg.drift_down_pct, 2.5)

    def test_shape_filter_fields_reject_bad_types_and_ranges(self):
        bad = [
            {"thin_spread_pct": -1.0},
            {"thin_spread_pct": 0},
            {"thin_spread_pct": 100.1},
            {"thin_spread_pct": "20"},
            {"thin_spread_pct": True},
            {"thin_spread_volume_awake": 0},
            {"thin_spread_volume_awake": -5},
            {"thin_spread_volume_awake": 2000.0},
            {"thin_spread_volume_awake": "2000"},
            {"thin_spread_volume_sleep": 0},
            {"thin_spread_volume_sleep": -5},
            {"thin_spread_volume_sleep": 5000.0},
            {"thin_spread_volume_sleep": "5000"},
            {"print_spike_pct": -0.1},
            {"print_spike_pct": 0},
            {"print_spike_pct": 100.1},
            {"print_spike_pct": "25"},
            {"drift_down_pct": -1.0},
            {"drift_down_pct": 0},
            {"drift_down_pct": 50.0},
            {"drift_down_pct": 100.0},
            {"drift_down_pct": "3"},
        ]
        for data in bad:
            with self.subTest(data=data):
                with self.assertRaises(ValueError):
                    self.load_data(data)

    def test_constructor_cannot_disable_dry_run(self):
        self.assertIs(Config(dry_run=False).dry_run, True)


if __name__ == "__main__":
    unittest.main()
