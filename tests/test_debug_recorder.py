"""Offline tests for flipper/debug_recorder.py and its config fields.

Uses tempfile dirs, small synthetic numpy frames and an injected fake
clock -- never the real debug dir or a live client.
Run: flipper\\.venv\\Scripts\\python.exe -m unittest tests.test_debug_recorder tests.test_plugin_config -v
"""
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import cv2
import numpy as np

from flipper import debug_recorder as dr
from flipper.config import Config
from flipper.debug_recorder import DebugFrameRecorder, StateFrameRecorder


class FakeClock:
    def __init__(self, t=1_700_000_000.0):
        self.t = float(t)

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


def frame(color=(10, 20, 30), size=(24, 32)):
    h, w = size
    return np.full((h, w, 3), color, dtype=np.uint8)


class RecorderTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name) / "states"
        self.clock = FakeClock()

    def tearDown(self):
        self._tmp.cleanup()

    def make(self, **kw):
        kw.setdefault("clock", self.clock)
        kw.setdefault("run_id", "test-run")
        return DebugFrameRecorder(self.dir, **kw)

    def pngs(self):
        if not self.dir.exists():
            return []
        return sorted(p for p in self.dir.iterdir()
                      if p.name.startswith("state_") and p.suffix == ".png"
                      and ".tmp." not in p.name)


class DedupTest(RecorderTestBase):
    def test_same_key_twice_one_file_changed_key_next_force_writes(self):
        rec = self.make()
        f = frame()
        p1 = rec.record_transition(f, "ge_open", metadata={"from_state": "world",
                                                           "to_state": "ge"})
        self.assertIsNotNone(p1)
        self.assertTrue(p1.exists())
        self.assertEqual(rec.last_key, "ge_open")
        self.assertEqual(rec.total_saved, 1)

        # Polling with the same key is a cheap no-op.
        self.assertIsNone(rec.record_transition(f, "ge_open"))
        self.assertEqual(len(self.pngs()), 1)
        self.assertEqual(rec.total_saved, 1)
        self.assertEqual(rec.dropped_count, 0)

        # A changed key writes the next frame.
        p2 = rec.record_transition(frame((200, 0, 0)), "offer_view")
        self.assertIsNotNone(p2)
        self.assertNotEqual(p1, p2)
        self.assertEqual(len(self.pngs()), 2)

        # force=True writes even for the same key.
        p3 = rec.record_transition(f, "offer_view", force=True)
        self.assertIsNotNone(p3)
        self.assertEqual(len(self.pngs()), 3)
        self.assertEqual(rec.total_saved, 3)

    def test_none_key_never_dedupes(self):
        rec = self.make()
        self.assertIsNotNone(rec.record_transition(frame(), None))
        self.assertIsNotNone(rec.record_transition(frame(), None))
        self.assertEqual(len(self.pngs()), 2)

    def test_disabled_writes_nothing(self):
        rec = self.make(enabled=False)
        self.assertIsNone(rec.record_transition(frame(), "x"))
        self.assertEqual(self.pngs(), [])
        self.assertEqual(rec.dropped_count, 0)
        self.assertFalse(self.dir.exists())

    def test_alias_is_same_class(self):
        self.assertIs(StateFrameRecorder, DebugFrameRecorder)


class SidecarTest(RecorderTestBase):
    def test_sidecar_contents_and_hash(self):
        rec = self.make()
        p = rec.record_transition(
            frame(), "buy_confirm", label="GE/Buy Confirm ../evil",
            metadata={"from_state": "offer", "to_state": "confirm",
                      "slot": 1, "bridge_timestamp": 123})
        self.assertIsNotNone(p)
        # Filename is sortable, sanitized, traversal-free.
        self.assertTrue(p.name.startswith("state_"))
        self.assertNotIn("..", p.name)
        self.assertNotIn("/", p.name)
        self.assertNotIn("\\", p.name)
        self.assertLessEqual(len(p.name), 90)

        sidecar_path = p.with_suffix(".json")
        self.assertTrue(sidecar_path.exists())
        data = json.loads(sidecar_path.read_text(encoding="utf-8"))
        self.assertEqual(data["run_id"], "test-run")
        self.assertEqual(data["key"], "buy_confirm")
        self.assertEqual(data["timestamp"], self.clock.t)
        self.assertIn("T", data["timestamp_iso"])
        self.assertTrue(data["timestamp_iso"].endswith("Z"))
        self.assertEqual(data["sequence"], 1)
        self.assertEqual((data["width"], data["height"]), (32, 24))
        self.assertEqual(data["size_bytes"], p.stat().st_size)
        self.assertEqual(data["metadata"]["from_state"], "offer")
        self.assertEqual(data["metadata"]["slot"], 1)
        self.assertEqual(
            data["sha256"], hashlib.sha256(p.read_bytes()).hexdigest())

        # Written PNG is decodable lossless.
        img = cv2.imread(str(p), cv2.IMREAD_UNCHANGED)
        self.assertIsNotNone(img)
        self.assertEqual(img.shape, (24, 32, 3))

        # No temp files left behind, no JSONL manifest.
        names = [x.name for x in self.dir.iterdir()]
        self.assertFalse(any(".tmp." in n for n in names), names)
        self.assertFalse(any(n.endswith(".jsonl") for n in names))

    def test_frames_sorted_newest_last_with_limit(self):
        rec = self.make()
        for i, key in enumerate(["a", "b", "c"]):
            rec.record_transition(frame((i * 10, 0, 0)), key)
            self.clock.advance(1)
        frames = rec.frames()
        self.assertEqual([f["key"] for f in frames], ["a", "b", "c"])
        self.assertEqual([f["sequence"] for f in frames], [1, 2, 3])
        self.assertEqual([f["key"] for f in rec.frames(limit=2)], ["b", "c"])
        self.assertEqual(rec.frames(limit=0), [])
        self.assertEqual(frames[0]["run_id"], "test-run")
        self.assertEqual(frames[0]["size_bytes"], frames[0]["bytes"])


class CleanupTest(RecorderTestBase):
    def test_ttl_deletes_old_png_and_sidecar_keeps_newer_and_unrelated(self):
        rec = self.make(retention_min=10.0, cleanup_interval_s=100000.0)
        t0 = self.clock.t
        old = rec.record_transition(frame(), "old")
        self.clock.advance(11 * 60)
        new = rec.record_transition(frame((9, 9, 9)), "new")

        # Unrelated user file in the same dedicated dir, backdated.
        notes = self.dir / "notes.png"
        notes.write_bytes(b"not a screenshot")
        os.utime(notes, (t0, t0))
        other = self.dir / "state_notes.txt"
        other.write_text("keep me", encoding="utf-8")
        os.utime(other, (t0, t0))

        result = rec.cleanup()
        self.assertFalse(old.exists(), result)
        self.assertFalse(old.with_suffix(".json").exists())
        self.assertTrue(new.exists())
        self.assertTrue(notes.exists())
        self.assertTrue(other.exists())
        self.assertGreaterEqual(result["removed_png"], 1)
        self.assertEqual(result["remaining_files"], 1)
        self.assertEqual(result["remaining_bytes"], new.stat().st_size)

        # Idempotent: a second sweep removes nothing more.
        again = rec.cleanup()
        self.assertEqual(again["removed_png"], 0)
        self.assertTrue(new.exists())

    def test_future_dated_frame_not_ttl_deleted(self):
        rec = self.make(retention_min=10.0, cleanup_interval_s=100000.0)
        p = rec.record_transition(frame(), "future")
        # Clock goes backwards: age is negative, must not delete.
        self.clock.t -= 3600
        rec.cleanup()
        self.assertTrue(p.exists())

    def test_orphan_sidecar_and_stale_tmp_cleanup_young_tmp_kept(self):
        rec = self.make(retention_min=10_000.0, cleanup_interval_s=100000.0)
        t0 = self.clock.t
        keep = rec.record_transition(frame(), "keep")

        orphan = self.dir / "state_20200101T000000000000Z_00000099_orphan.json"
        orphan.write_text("{}", encoding="utf-8")

        stale_tmp = self.dir / "state_20200101T000000000000Z_00000098_x.tmp.png"
        stale_tmp.write_bytes(b"partial")
        os.utime(stale_tmp, (t0, t0))

        young_tmp = self.dir / "state_20200101T000000000000Z_00000097_y.tmp.png"
        young_tmp.write_bytes(b"partial")
        os.utime(young_tmp, (t0 + 3500, t0 + 3500))

        self.clock.t = t0 + 3600  # >10 min after stale, <10 min after young
        result = rec.cleanup()
        self.assertFalse(orphan.exists(), result)
        self.assertFalse(stale_tmp.exists(), result)
        self.assertTrue(young_tmp.exists(), result)
        self.assertTrue(keep.exists())
        self.assertGreaterEqual(result["removed_orphans"], 1)
        self.assertGreaterEqual(result["removed_temps"], 1)

    def test_cleanup_on_missing_dir_is_zeroed(self):
        rec = self.make()
        result = rec.cleanup()
        self.assertEqual(result["removed_files"], 0)
        self.assertEqual(result["remaining_files"], 0)
        self.assertEqual(result["remaining_bytes"], 0)


class CapTest(RecorderTestBase):
    def test_max_files_fifo_eviction(self):
        rec = self.make(max_files=3)
        paths = []
        for i in range(5):
            paths.append(rec.record_transition(
                frame((i * 30, 0, 0)), f"k{i}"))
            self.clock.advance(1)
        remaining = self.pngs()
        self.assertEqual(len(remaining), 3)
        self.assertFalse(paths[0].exists())
        self.assertFalse(paths[1].exists())
        for p in paths[2:]:
            self.assertTrue(p.exists())
        self.assertEqual([f["key"] for f in rec.frames()], ["k2", "k3", "k4"])

    def test_byte_cap_enforced_after_record_with_patched_cap(self):
        rec = self.make()
        rec._max_disk_bytes = 1000  # tiny internal cap, real small files
        last = None
        for i in range(10):
            last = rec.record_transition(frame((i * 20, 100, 0)), f"k{i}")
            self.clock.advance(1)
            total = sum(p.stat().st_size for p in self.pngs())
            self.assertLessEqual(total, 1000,
                                 f"after record {i}: {total} bytes")
        self.assertTrue(last.exists())
        self.assertLess(len(self.pngs()), 10)

    def test_enforce_limits_byte_limit_override_evicts_oldest_first(self):
        rec = self.make(cleanup_interval_s=100000.0)
        paths = []
        for i in range(6):
            paths.append(rec.record_transition(frame((i * 40, 0, 0)), f"k{i}"))
            self.clock.advance(1)
        before = sum(p.stat().st_size for p in self.pngs())
        self.assertGreater(before, 500)

        result = rec._enforce_limits(byte_limit=500)
        remaining = self.pngs()
        total = sum(p.stat().st_size for p in remaining)
        self.assertLessEqual(total, 500)
        self.assertLess(result["remaining_bytes"], before)
        self.assertTrue(paths[-1].exists())          # newest survives
        self.assertFalse(paths[0].exists())          # oldest evicted first
        self.assertFalse(paths[0].with_suffix(".json").exists())
        self.assertEqual([p.name for p in remaining],
                         sorted(p.name for p in remaining))


class FailureTest(RecorderTestBase):
    def test_invalid_frames_dropped_without_raising(self):
        rec = self.make()
        good = rec.record_transition(frame(), "good")
        self.assertIsNotNone(good)

        for bad in (None, np.zeros((0, 0, 3), dtype=np.uint8),
                    np.zeros((5,), dtype=np.uint8), [[1, 2], [3, 4]],
                    "not an array"):
            with self.subTest(bad=type(bad).__name__):
                self.assertIsNone(
                    rec.record_transition(bad, f"bad-{rec.dropped_count}"))
        self.assertEqual(rec.dropped_count, 5)
        self.assertEqual(rec.last_key, "good")  # failures latch nothing
        self.assertEqual(len(self.pngs()), 1)
        names = [p.name for p in self.dir.iterdir()]
        self.assertFalse(any(".tmp." in n for n in names), names)

    def test_imwrite_false_and_cv2_error_dropped_then_retry_succeeds(self):
        rec = self.make()
        with mock.patch.object(dr.cv2, "imwrite", return_value=False):
            self.assertIsNone(rec.record_transition(frame(), "k1"))
        self.assertEqual(rec.dropped_count, 1)
        self.assertEqual(rec.last_key, None)
        self.assertEqual(self.pngs(), [])

        with mock.patch.object(
                dr.cv2, "imwrite",
                side_effect=lambda *a, **k: (_ for _ in ()).throw(
                    cv2.error("boom"))):
            self.assertIsNone(rec.record_transition(frame(), "k1"))
        self.assertEqual(rec.dropped_count, 2)
        names = [p.name for p in self.dir.iterdir()] if self.dir.exists() else []
        self.assertFalse(any(".tmp." in n for n in names), names)

        # Same key retries successfully once writes work again.
        p = rec.record_transition(frame(), "k1")
        self.assertIsNotNone(p)
        self.assertEqual(rec.last_key, "k1")
        self.assertEqual(rec.total_saved, 1)
        self.assertEqual(rec.dropped_count, 2)


class ConfigDebugTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def load_data(self, data):
        p = self.dir / "config.json"
        p.write_text(json.dumps(data), encoding="utf-8")
        return Config.load(p)

    def test_defaults(self):
        cfg = Config()
        self.assertIs(cfg.debug_transitions, True)
        self.assertEqual(cfg.debug_retention_min, 120.0)
        self.assertEqual(cfg.debug_max_disk_mb, 2048)
        self.assertEqual(cfg.debug_max_files, 20000)
        self.assertEqual(cfg.debug_cleanup_interval_s, 30.0)

    def test_valid_overrides_accepted_and_typed(self):
        cfg = self.load_data({
            "debug_transitions": False,
            "debug_retention_min": 60,          # int coerced to float
            "debug_max_disk_mb": 64,
            "debug_max_files": 100,
            "debug_cleanup_interval_s": 5,
        })
        self.assertIs(cfg.debug_transitions, False)
        self.assertEqual(cfg.debug_retention_min, 60.0)
        self.assertIsInstance(cfg.debug_retention_min, float)
        self.assertIsInstance(cfg.debug_cleanup_interval_s, float)
        self.assertEqual(cfg.debug_max_disk_mb, 64)
        self.assertEqual(cfg.debug_max_files, 100)
        self.assertTrue(cfg.dry_run)  # unchanged invariant

    def test_upper_bounds_accepted(self):
        cfg = self.load_data({
            "debug_retention_min": 7 * 24 * 60,
            "debug_max_disk_mb": 65536,
            "debug_max_files": 1_000_000,
        })
        self.assertEqual(cfg.debug_retention_min, 10080.0)

    def test_rejects_out_of_range(self):
        bad = [
            {"debug_retention_min": 0},
            {"debug_retention_min": -5},
            {"debug_retention_min": 7 * 24 * 60 + 1},
            {"debug_max_disk_mb": 0},
            {"debug_max_disk_mb": 63},
            {"debug_max_disk_mb": 65537},
            {"debug_max_files": 0},
            {"debug_max_files": 99},
            {"debug_max_files": 1_000_001},
            {"debug_cleanup_interval_s": 0},
            {"debug_cleanup_interval_s": 0.5},
            {"debug_cleanup_interval_s": -1},
        ]
        for data in bad:
            with self.subTest(data=data):
                with self.assertRaises(ValueError):
                    self.load_data(data)
        # Constructor path validates too.
        with self.assertRaises(ValueError):
            Config(debug_retention_min=0)
        with self.assertRaises(ValueError):
            Config(debug_max_disk_mb=63)

    def test_rejects_wrong_types(self):
        bad = [
            {"debug_transitions": 1},
            {"debug_transitions": "yes"},
            {"debug_transitions": None},
            {"debug_retention_min": "120"},
            {"debug_retention_min": True},
            {"debug_max_disk_mb": 2048.0},
            {"debug_max_disk_mb": "2048"},
            {"debug_max_disk_mb": True},
            {"debug_max_files": 20000.0},
            {"debug_max_files": "20000"},
            {"debug_cleanup_interval_s": "30"},
            {"debug_cleanup_interval_s": False},
        ]
        for data in bad:
            with self.subTest(data=data):
                with self.assertRaises(ValueError):
                    self.load_data(data)


if __name__ == "__main__":
    unittest.main()
