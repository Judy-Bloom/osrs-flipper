"""Offline regressions for the Antipoison(4) setup-name refusal and the
clean pre-Confirm skip architecture.

Live failure (2026-12-24 15:50): the GE setup screen clearly showed
``Antipoison(4)`` qty 86 @1,024, but the setup-name OCR gate refused
(it observed only ``antipoison`` -- the glyph pack had no digit glyphs,
so the glyph matcher fell through, and WinRT dropped the ``(4)``).
The Supervisor then treated the clean back-out as a placement failure
every poll, burning slot 2 with ``buy_state_slot_*`` screenshots.

Safety: temp DBs/dirs only; no real ledger/debug writes, no input,
no network.  GE clients here are dry-run/stubbed like the existing
suites.
"""
from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np  # noqa: E402

from flipper import ocr as ocr_mod  # noqa: E402
from flipper.config import Config  # noqa: E402
from flipper.ge import GEClient, State  # noqa: E402
from flipper.supervisor import Supervisor  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
ANTIPOISON_PNGS = [
    ROOT / "flipper/debug/failures/setup_name_refused_buy_20261224T155041_41881.png",
    ROOT / "flipper/debug/failures/setup_name_refused_buy_20261224T155143_03790.png",
]


def _load_png(path):
    import cv2
    frame = cv2.imread(str(path))
    return frame


# -- OCR: dose digits must distinguish, spacing variants must match -----------
class AntipoisonDoseOcrTests(unittest.TestCase):
    def test_dose_number_distinguishes_and_spacing_matches(self):
        self.assertTrue(ocr_mod.names_match("Antipoison(4)", "Antipoison (4)"))
        self.assertTrue(ocr_mod.names_match("Antipoison (4)", "Antipoison(4)"))
        self.assertFalse(ocr_mod.names_match("Antipoison(4)", "Antipoison(1)"))
        self.assertFalse(ocr_mod.names_match("Antipoison(4)", "Antipoison(3)"))
        self.assertFalse(ocr_mod.names_match("Bones", "Monkey bones"))
        self.assertFalse(ocr_mod.names_match("Antipoison", "Antipoison(4)"))

    def test_real_failure_frames_match_dose4_not_dose1(self):
        for path in ANTIPOISON_PNGS:
            if not path.exists():
                self.skipTest(f"missing frame {path}")
            frame = _load_png(path)
            with self.subTest(frame=path.name):
                glyph_text = ocr_mod.GlyphTemplateOcr().read_setup_text(frame)
                self.assertTrue(
                    ocr_mod.names_match(glyph_text, "Antipoison(4)"), glyph_text)
                ok4, detail4 = ocr_mod.setup_name_matches(frame, "Antipoison(4)")
                self.assertTrue(ok4, detail4)
                ok1, _ = ocr_mod.setup_name_matches(frame, "Antipoison(1)")
                self.assertFalse(ok1)
                ok3, _ = ocr_mod.setup_name_matches(frame, "Antipoison(3)")
                self.assertFalse(ok3)


class PartialGlyphFallbackTests(unittest.TestCase):
    """A confident-but-non-matching glyph candidate must not end the
    check: external backends get a chance to positively match, and a
    wrong item stays refused when every backend agrees it is wrong."""

    def _frame(self):
        return np.zeros((1000, 1200, 3), dtype=np.uint8)

    def test_partial_glyph_then_external_backend_match(self):
        def fake_read_many(self_, images):
            if self_.use_glyph:
                return ["antipoison", "antipoison"]
            return ["Antipoison(4)", ""]

        with mock.patch.object(ocr_mod.GlyphTemplateOcr, "read_setup_text",
                               return_value="antipoison"), \
                mock.patch.object(ocr_mod.CompositeOcr, "read_many", fake_read_many):
            ok, detail = ocr_mod.setup_name_matches(self._frame(), "Antipoison(4)")
        self.assertTrue(ok, detail)

    def test_wrong_item_stays_refused_when_all_backends_agree(self):
        def fake_read_many(self_, images):
            return ["Bones", "Bones"]

        with mock.patch.object(ocr_mod.GlyphTemplateOcr, "read_setup_text",
                               return_value="Bones"), \
                mock.patch.object(ocr_mod.CompositeOcr, "read_many", fake_read_many):
            ok, detail = ocr_mod.setup_name_matches(self._frame(), "Monkey bones")
        self.assertFalse(ok, detail)
        self.assertIn("Bones", detail)


# -- Supervisor: clean pre-Confirm skip vs strict post-Confirm failure --------
from test_supervisor_safety import FakeClient, cand  # noqa: E402


class PreconfirmSkipSupervisorTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.state_box = {}
        self._sups = []

    def tearDown(self):
        for sup in self._sups:
            sup.close()
        self._tmp.cleanup()

    def _make_sup(self, candidates, client):
        from test_supervisor_safety import trusted_state
        self.state = trusted_state()
        cfg = Config()
        cfg.db_path = str(self.dir / "ledger.db")
        cfg.debug_dir = str(self.dir / "debug")
        cfg.expected_account_hash = 12345
        cfg.expected_rsn = None
        sup = Supervisor(cfg, client)
        sup.bridge_reader = lambda **kw: self.state
        sup.events_reader = lambda since_ms=0, **kw: []
        sup._ranked = lambda *a, **kw: list(candidates)
        sup.prices = SimpleNamespace(
            mapping=lambda: {
                2222: SimpleNamespace(id=2222, name="Refused item", limit=100000, icon="r.png"),
                3333: SimpleNamespace(id=3333, name="Good item", limit=100000, icon="g.png"),
                4444: SimpleNamespace(id=4444, name="Next item", limit=100000, icon="n.png"),
            },
            latest=lambda: {}, five_min=lambda: {}, one_hour=lambda: {})
        self._sups.append(sup)
        return sup

    def _set_offer(self, slot, o):
        self.state["grandExchange"]["offers"][str(slot)] = o

    def _placing_mutation(self):
        from test_supervisor_safety import NOW_MS

        def mut(client, args, kw):
            name, qty, price = args
            slot = kw.get("slot_index", 0)
            client.last_confirm_attempted = True
            o = {"slot": slot, "state": "BUYING", "itemId": kw.get("item_id"),
                 "itemName": name, "listedPrice": price, "totalQuantity": qty,
                 "completedQuantity": 0, "remainingQuantity": qty,
                 "collectedQuantity": 0, "collectedCoins": 0, "spent": 0,
                 "placedAt": NOW_MS(), "observedAt": NOW_MS(),
                 "seenThisSession": True}
            self._set_offer(slot, o)
            client.last_confirmed_offer = dict(o)
            client.last_confirmed_offer_slot = slot
        return mut

    def test_clean_refusal_skips_and_tries_next_candidate(self):
        client = FakeClient(dry_run=False)
        client.last_confirm_attempted = False
        client.last_setup_refusal_reason = "name_ocr"
        client.buy_result = State.UNKNOWN
        place = self._placing_mutation()

        def mut(cl, args, kw):
            if args[0] == "Refused item":
                cl.last_confirm_attempted = False
                cl.last_setup_refusal_reason = "name_ocr"
                cl.buy_result = State.UNKNOWN
                return
            cl.buy_result = State.GE_OPEN
            place(cl, args, kw)

        client.buy_mutation = mut
        cands = [cand(item_id=2222, name="Refused item", buy=100, qty=1000, margin=90),
                 cand(item_id=3333, name="Good item", buy=100, qty=1000, margin=90)]
        sup = self._make_sup(cands, client)
        out = sup._place_buys(sup._offers(self.state), 2_000_000, state=self.state)
        self.assertTrue(any("skipped pre-confirm" in a for a in out), out)
        self.assertTrue(any("bought 1000x Good item" in a for a in out), out)
        self.assertFalse(any("NOT Bridge-verified" in a for a in out), out)
        # No supervisor buy_state_slot_* failure screenshot for a clean skip.
        self.assertFalse(any(c["tag"].startswith("buy_state_slot")
                             for c in client.save_failure_calls),
                         client.save_failure_calls)
        self.assertEqual(sup._tech_fail_streak, 0)
        self.assertTrue(sup._is_preconfirm_skipped(2222))
        # name_ocr tier is now 180s (was 600s): >120s and <300s out.
        self.assertGreater(sup._preconfirm_skip_until[2222], time.time() + 120)
        self.assertLess(sup._preconfirm_skip_until[2222], time.time() + 300)

        # Next cycle: refused item is filtered out by the cooldown.
        n_before = len([c for c in client.find("setup_buy_offer")
                        if c["args"][0] == "Refused item"])
        out2 = sup._place_buys(sup._offers(self.state), 2_000_000, state=self.state)
        n_after = len([c for c in client.find("setup_buy_offer")
                       if c["args"][0] == "Refused item"])
        self.assertEqual(n_after, n_before, out2)
        sup.close()

    def test_post_confirm_mismatch_stays_strict(self):
        client = FakeClient(dry_run=False)
        client.last_confirm_attempted = True  # Confirm WAS clicked
        client.last_setup_refusal_reason = None
        client.buy_result = State.UNKNOWN
        sup = self._make_sup(
            [cand(item_id=2222, name="Refused item", buy=100, qty=1000, margin=90)],
            client)
        out = sup._place_buys(sup._offers(self.state), 2_000_000, state=self.state)
        self.assertTrue(any("NOT Bridge-verified" in a for a in out), out)
        self.assertTrue(any(c["tag"].startswith("buy_state_slot")
                            for c in client.save_failure_calls),
                        client.save_failure_calls)
        self.assertFalse(sup._is_preconfirm_skipped(2222))
        sup.close()

    def test_missing_attribute_defaults_to_strict(self):
        # Legacy fakes without last_confirm_attempted: strict behaviour.
        client = FakeClient(dry_run=False)
        self.assertFalse(hasattr(client, "last_confirm_attempted"))
        client.buy_result = State.UNKNOWN
        sup = self._make_sup(
            [cand(item_id=2222, name="Refused item", buy=100, qty=1000, margin=90)],
            client)
        out = sup._place_buys(sup._offers(self.state), 2_000_000, state=self.state)
        self.assertTrue(any("NOT Bridge-verified" in a for a in out), out)
        sup.close()

    def test_sell_clean_refusal_cools_down_without_screenshot(self):
        client = FakeClient(dry_run=False)
        client.last_confirm_attempted = False
        client.last_setup_refusal_reason = "name_ocr"
        client.sell_result = State.UNKNOWN
        sup = self._make_sup([], client)
        # Bridge inventory stack for _place_sell_leg's entry lookup.
        self.state["inventory"]["items"]["stack2222"] = {
            "slot": 5, "id": 2222, "name": "Refused item", "quantity": 100, "price": 100}
        sup._icon_for = lambda item_id: "r.png"
        ok, _ = sup._place_sell_leg(0, 2222, "Refused item", 100, 200, 100)
        self.assertFalse(ok)
        self.assertTrue(sup._is_sell_skipped(2222))
        self.assertFalse(any(c["tag"].startswith("sell_leg_state")
                             for c in client.save_failure_calls),
                         client.save_failure_calls)
        n_before = len(client.find("setup_sell_offer"))
        ok2, _ = sup._place_sell_leg(0, 2222, "Refused item", 100, 200, 100)
        self.assertFalse(ok2)
        self.assertEqual(len(client.find("setup_sell_offer")), n_before)
        sup.close()


# -- GEClient attribute transitions (stubbed live drive) ----------------------
from test_setup_smoothness import (  # noqa: E402
    Base as GeBase,
    bridge_state,
    buying_offer,
    CONFIRM_BTN,
    State as GeState,
)
from flipper.ge import SEARCH_ICON, SLOT_BUY_ICONS, BACK_BTN  # noqa: E402


class ConfirmAttemptedAttributeTests(GeBase):
    ITEM = 527

    def _buy_client(self, entry_seq):
        client = self.make_client(live=True)
        state_box = {"state": GeState.GE_OPEN}
        client.detect = self._detect_stub(state_box)
        client.find_empty_slots = lambda frame: [0]
        client._set_qty_price = lambda q, p: True
        client._icon_search_candidates = lambda f, i: ([2], [])
        client._ocr_find_label_matches = lambda f, n, idx: [2]
        client.verify_setup_icon = lambda f, i: (True, "ok")
        seq = list(entry_seq)
        client.verify_setup_entry = (
            lambda f, q, p, **kw: seq.pop(0) if seq else (True, "ok"))
        client.verify_setup_total = lambda f, q, p, side="buy", item_id=None: (True, "ok")
        client._price_prompt_visible = lambda f: True
        client._entry_prompt_open = lambda f: True
        bstate = bridge_state()
        client.bridge_reader = lambda: bstate
        cell_pt = client.search_result_cell(2)

        def on_click(x, y):
            if (x, y) == SLOT_BUY_ICONS[0]:
                state_box["state"] = GeState.GE_SETUP
            elif (x, y) == SEARCH_ICON:
                state_box["state"] = GeState.GE_SEARCH
            elif (x, y) == cell_pt:
                state_box["state"] = GeState.GE_SETUP_READY
            elif (x, y) == BACK_BTN:
                state_box["state"] = GeState.GE_OPEN
            elif (x, y) == CONFIRM_BTN:
                state_box["state"] = GeState.GE_OPEN
                bstate["grandExchange"]["offers"]["0"] = buying_offer(0, price=548)
        client.input.on_click = on_click
        client.input.on_escape = lambda: state_box.update(state=GeState.GE_SETUP_READY)
        return client

    def test_clean_entry_refusal_never_attempts_confirm(self):
        client = self._buy_client([(False, "mismatch"), (False, "mismatch")])
        client.last_confirm_attempted = True  # stale from a previous setup
        result = client.setup_buy_offer(
            "Bones", 10, 548, slot_index=0, confirm=True,
            item_id=self.ITEM, icon_file="Bones.png")
        self.assertIs(result, GeState.UNKNOWN)
        self.assertFalse(client.last_confirm_attempted)
        self.assertEqual(client.last_setup_refusal_reason, "entry_mismatch")
        self.assertNotIn(CONFIRM_BTN, client.input.clicks)
        self.assertIsNone(client.last_confirmed_offer_slot)

    def test_successful_confirm_marks_attempted(self):
        client = self._buy_client([(True, "ok")])
        result = client.setup_buy_offer(
            "Bones", 10, 548, slot_index=0, confirm=True,
            item_id=self.ITEM, icon_file="Bones.png")
        self.assertIs(result, GeState.GE_OPEN)
        self.assertTrue(client.last_confirm_attempted)
        self.assertIn(CONFIRM_BTN, client.input.clicks)

    def test_reset_at_setup_start_on_early_refusal(self):
        client = self.make_client(live=True)
        client.last_confirm_attempted = True
        client.last_setup_refusal_reason = "name_ocr"
        client.detect = lambda frame: (GeState.GE_SETUP_READY, {})
        result = client.setup_buy_offer(
            "Bones", 10, 548, slot_index=0, confirm=True,
            item_id=self.ITEM, icon_file="Bones.png")
        self.assertIs(result, GeState.GE_SETUP_READY)
        self.assertFalse(client.last_confirm_attempted)
        self.assertEqual(client.last_setup_refusal_reason, "not_ge_open")


if __name__ == "__main__":
    unittest.main()
