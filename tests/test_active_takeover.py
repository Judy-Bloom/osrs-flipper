"""Offline tests for ACTIVE-mode takeover of resting offers."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flipper.supervisor import Supervisor  # noqa: E402


def _offer(slot, name, kind):
    return {
        "slot": slot,
        "state": "BUYING" if kind == "active_buy" else "SELLING",
        "itemId": 100 + slot,
        "itemName": name,
        "listedPrice": 10 + slot,
        "totalQuantity": 100,
        "completedQuantity": 0,
        "placedAt": 123456789,
        "personal": True,
    }


class ActiveTakeoverTests(unittest.TestCase):
    def _sup(self, *, dry=False, mode="awake"):
        sup = Supervisor.__new__(Supervisor)
        sup.client = SimpleNamespace(input=SimpleNamespace(dry_run=dry))
        sup.mode = mode
        sup._active_takeover_pending = True
        sup._operator_stop_requested = lambda: False
        calls = []
        audits = []

        def cancel(offer, reason="", cooldown_hours=None):
            calls.append((dict(offer), reason, cooldown_hours))
            return True, f"cancelled slot {offer['slot']}"

        sup._cancel_and_collect_offer = cancel
        sup._audit_event = lambda ev, **kw: audits.append((ev, kw))
        sup._auto_cancel_resting_enabled = lambda: True
        return sup, calls, audits

    def test_takeover_interrupts_all_resting_offers_once(self):
        offers = [_offer(0, "Silver ore", "active_sell"),
                  _offer(1, "Raw lobster", "active_sell"),
                  _offer(2, "Plank", "active_buy")]
        sup, calls, audits = self._sup()
        out = sup._stall_actions(offers)
        self.assertEqual([c[0]["slot"] for c in calls], [0, 1, 2])
        self.assertTrue(all(c[1] == "ACTIVE takeover" and c[2] == 0.0
                            for c in calls))
        self.assertEqual(len(out), 3)
        self.assertFalse(sup._active_takeover_pending)
        self.assertEqual(
            sum(1 for ev, _kw in audits
                if ev == "active_takeover_interrupt"), 3)
        # Once cleared, the takeover does not run again.
        sup._auto_cancel_resting_enabled = lambda: False
        calls.clear()
        self.assertEqual(sup._stall_actions(offers), [])
        self.assertEqual(calls, [])

    def test_failed_interrupt_keeps_takeover_pending_for_retry(self):
        offers = [_offer(0, "Silver ore", "active_sell"),
                  _offer(1, "Raw lobster", "active_sell")]
        sup, _calls, _audits = self._sup()
        sup._cancel_and_collect_offer = (
            lambda offer, reason="", cooldown_hours=None:
            (offer["slot"] == 0, f"slot {offer['slot']} result"))
        out = sup._stall_actions(offers)
        self.assertTrue(sup._active_takeover_pending)
        self.assertEqual(out, ["slot 0 result", "slot 1 result"])

    def test_dry_run_previews_without_cancelling(self):
        offers = [_offer(0, "Silver ore", "active_sell")]
        sup, calls, _audits = self._sup(dry=True)
        out = sup._stall_actions(offers)
        self.assertEqual(calls, [])
        self.assertFalse(sup._active_takeover_pending)
        self.assertEqual(len(out), 1)
        self.assertIn("would interrupt", out[0])
        self.assertIn("Silver ore", out[0])

    def test_takeover_waits_outside_active_mode(self):
        offers = [_offer(0, "Silver ore", "active_sell")]
        sup, calls, _audits = self._sup(mode="afk")
        self.assertEqual(sup._stall_actions(offers), [])
        self.assertEqual(calls, [])
        self.assertTrue(sup._active_takeover_pending)


if __name__ == "__main__":
    unittest.main()
