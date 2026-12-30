"""Tests for the optional structured action trace ("debugger" JSONL)."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from flipper import action_trace  # noqa: E402
from flipper.config import Config  # noqa: E402
from flipper.ge import GEClient  # noqa: E402
from test_supervisor_safety import (  # noqa: E402
    ACCOUNT, FakeClient, Supervisor, trusted_state,
)


class ActionTraceUnitTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        action_trace.disable()
        self._env = mock.patch.dict(os.environ, {}, clear=False)
        self._env.start()
        for k in ("FLIPPER_ACTION_TRACE", "FLIPPER_ACTION_TRACE_PATH"):
            os.environ.pop(k, None)

    def tearDown(self):
        action_trace.disable()
        self._env.stop()
        self._tmp.cleanup()

    def _cfg(self, **kw):
        cfg = Config()
        cfg.debug_dir = str(self.dir / "debug")
        for k, v in kw.items():
            setattr(cfg, k, v)
        return cfg

    def test_disabled_by_default_writes_nothing(self):
        cfg = self._cfg()
        self.assertFalse(cfg.action_trace_enabled)
        self.assertIsNone(action_trace.configure(cfg, debug_dir=cfg.debug_dir))
        action_trace.emit("test", "noop", "should not write")
        self.assertFalse(action_trace.is_enabled())
        self.assertEqual(action_trace.read_records(
            self.dir / "debug" / "logs" / "action-trace.jsonl"), [])

    def test_enabled_writes_jsonl_records_with_details(self):
        cfg = self._cfg(action_trace_enabled=True)
        path = action_trace.configure(cfg, debug_dir=cfg.debug_dir,
                                      run_id="run-test")
        self.assertEqual(path, self.dir / "debug" / "logs" / "action-trace.jsonl")
        action_trace.emit("supervisor", "action", "bought 10x Bones @100",
                          details={"slot": 0, "price": 100, "pin": "9999"})
        action_trace.emit("ge", "CLICK", "frame=(1,2)", fast=False)
        recs = action_trace.read_records(path)
        self.assertEqual(len(recs), 2)
        a, b = recs
        self.assertEqual(a["v"], 1)
        self.assertEqual(a["source"], "supervisor")
        self.assertEqual(a["kind"], "action")
        self.assertEqual(a["message"], "bought 10x Bones @100")
        self.assertEqual(a["run_id"], "run-test")
        self.assertEqual(a["details"]["slot"], 0)
        self.assertEqual(a["details"]["pin"], "<redacted>")
        self.assertIn("ts_ms", a)
        self.assertLess(a["seq"], b["seq"])
        self.assertEqual(b["details"]["fast"], False)

    def test_env_enables_and_path_override(self):
        target = self.dir / "custom" / "trace.jsonl"
        os.environ["FLIPPER_ACTION_TRACE"] = "1"
        os.environ["FLIPPER_ACTION_TRACE_PATH"] = str(target)
        cfg = self._cfg()  # config flag stays false; env turns it on
        path = action_trace.configure(cfg, debug_dir=cfg.debug_dir)
        self.assertEqual(path, target)
        action_trace.emit("input", "click", "screen=(5,6)", x=5, y=6)
        recs = action_trace.read_records(target)
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["kind"], "click")

    def test_ge_ui_event_is_traced(self):
        cfg = self._cfg(action_trace_enabled=True)
        client = GEClient(cfg)
        try:
            client._ui_event("FLOW", "buy_start", item="Air rune", slot=0)
            recs = action_trace.read_records(
                self.dir / "debug" / "logs" / "action-trace.jsonl")
            self.assertTrue(any(r["source"] == "ge" and r["kind"] == "FLOW"
                                and r["message"] == "buy_start"
                                and r["details"].get("item") == "Air rune"
                                for r in recs), recs)
        finally:
            try:
                client.input.close()
            except Exception:
                pass

    def test_supervisor_init_log_and_audit_are_traced(self):
        cfg = self._cfg(action_trace_enabled=True)
        cfg.db_path = str(self.dir / "ledger.db")
        cfg.expected_account_hash = ACCOUNT
        cfg.expected_rsn = None
        sup = Supervisor(cfg, FakeClient(dry_run=True))
        try:
            sup._log_msg("hello trace")
            sup._audit_event("unit_event", value=7)
            recs = action_trace.read_records(
                self.dir / "debug" / "logs" / "action-trace.jsonl")
            self.assertTrue(any(r["source"] == "supervisor"
                                and r["kind"] == "log"
                                and r["message"] == "hello trace" for r in recs))
            self.assertTrue(any(r["source"] == "supervisor"
                                and r["kind"] == "audit"
                                and r["message"] == "unit_event"
                                and r["details"].get("value") == 7 for r in recs))
        finally:
            sup.close()


if __name__ == "__main__":
    unittest.main()
