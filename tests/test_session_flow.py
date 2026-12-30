"""Deterministic session-flow tests (2026-12-24): fast ROI-priority
``detect``, Vision ROI offsets, dialogue handling in GE navigation,
the logged-out stale-Bridge gate, and the ``ensure-ge`` CLI.

Offline only: real corpus PNGs are read read-only; every client /
supervisor / ledger is a stub or lives in a temp dir. No real window
input, no real ledger/debug/icons writes.
"""
from __future__ import annotations

import contextlib
import io
import re
import statistics
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import cv2  # noqa: E402
import numpy as np  # noqa: E402

import flipper.main as main_mod  # noqa: E402
import flipper.plugin_state as _ps  # noqa: E402
import test_supervisor_review_fixes as _revfixes  # noqa: E402
from flipper.ge import GEClient, State  # noqa: E402
from flipper.input_controller import PanicHalt  # noqa: E402
from flipper.vision import Match, Vision  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
STATES = REPO / "flipper" / "debug" / "states"
TEMPLATES = REPO / "flipper" / "templates"

LABEL_EXPECTED = {
    "ge_open": State.GE_OPEN,
    "ge_setup_ready": State.GE_SETUP_READY,
    "ge_setup": State.GE_SETUP,
    "ge_entry": State.GE_ENTRY,
    "ge_search": State.GE_SEARCH,
    "ge_offer": State.GE_OFFER,
    "ge_pin": State.GE_PIN,
    "login_disconnect": State.LOGIN_DISCONNECT,
    "unknown": State.UNKNOWN,
    "poll_open": State.POLL_OPEN,
    "bank_open": State.BANK_OPEN,
}
CRITICAL_LABELS = {"login_disconnect", "ge_pin", "ge_setup_ready", "ge_open"}


def _bare_client():
    client = object.__new__(GEClient)
    client.vision = Vision(TEMPLATES)
    return client


def _label_files():
    by_label: dict[str, list[Path]] = {}
    if STATES.exists():
        for f in sorted(STATES.glob("*.png")):
            m = re.search(r"_\d+_(.+)\.png$", f.name)
            if m:
                by_label.setdefault(m.group(1), []).append(f)
    return by_label


# The live daemon TTL-prunes ``flipper/debug/states`` (retention ~120 min)
# while these tests may be running, so the optional live-captured corpus can
# shrink or lose labels mid-run. Corpus-dependent tests must still run every
# assertion un-weakened whenever enough corpus is present, but skip cleanly
# (rather than hard-fail a presence/size gate) when it is not there.
_INSUFFICIENT_CORPUS = (
    "insufficient live debug/states corpus (TTL-pruned or absent); "
    "re-run while a live corpus is populated to exercise this check"
)


def _old_detect(vision, frame):
    """The pre-ROI full-frame logic, reproduced exactly for comparison."""
    matches = vision.find_all(frame)
    if ("login_disconnect" in matches or "login_disconnect_retry" in matches
            or "login_disconnect_failed" in matches):
        return State.LOGIN_DISCONNECT
    if "login_members_world" in matches: return State.LOGIN_MEMBERS_WORLD
    if "world_switcher" in matches: return State.WORLD_SWITCHER
    if "login_play" in matches: return State.LOGIN_PLAY
    if "login_splash" in matches: return State.LOGIN_SPLASH
    if "bank_pin_settings" in matches: return State.BANK_PIN_SETTINGS
    if "poll_exit_button" in matches: return State.POLL_OPEN
    if "poll_history_header" in matches: return State.POLL_OPEN
    if "ge_pin_bank" in matches: return State.BANK_PIN
    if "bank_header_title" in matches or "bank_interface" in matches:
        return State.BANK_OPEN
    if "ge_pin" in matches: return State.GE_PIN
    if "ge_search_prompt" in matches: return State.GE_SEARCH
    if "ge_qty_prompt" in matches or "ge_sell_qty_prompt" in matches: return State.GE_ENTRY
    if "ge_offer_status" in matches: return State.GE_OFFER
    if "ge_confirm" in matches: return State.GE_SETUP_READY
    if "ge_setup" in matches: return State.GE_SETUP
    if "ge_interface" in matches: return State.GE_OPEN
    return State.UNKNOWN


class VisionRoiTest(unittest.TestCase):
    def test_roi_offsets_match_full_frame(self):
        # (label, template): the template that defines that screen.
        cases = [("ge_open", "ge_interface"),
                 ("ge_setup_ready", "ge_confirm"),
                 ("ge_setup", "ge_setup"),
                 ("ge_pin", "ge_pin"),
                 # Any disconnect-dialog variant defines this screen: the
                 # white-Ok strip, the yellow [Try again] retry strip, or
                 # the yellow "Failed to login. / Please try again." strip.
                 ("login_disconnect",
                  ("login_disconnect", "login_disconnect_retry",
                   "login_disconnect_failed"))]
        by_label = _label_files()
        if not by_label:
            raise unittest.SkipTest(_INSUFFICIENT_CORPUS + ": no labeled frames")
        missing = [label for label, _t in cases if not by_label.get(label)]
        if missing:
            raise unittest.SkipTest(
                _INSUFFICIENT_CORPUS + f": missing labels {missing}")
        vision = Vision(TEMPLATES)
        checked = 0
        for label, tname in cases:
            files = by_label.get(label) or []
            tnames = tname if isinstance(tname, tuple) else (tname,)
            img = None
            full = None
            found_tname = tnames[0]
            for f in files:  # tolerate a frame pruned between listing and read
                frame = cv2.imread(str(f))
                if frame is None:
                    continue
                if img is None:
                    img = frame
                for tn in tnames:
                    hit_full = vision.find(frame, tn)
                    if hit_full is not None:
                        img, full, found_tname = frame, hit_full, tn
                        break
                if full is not None:
                    break
            if img is None:
                raise unittest.SkipTest(
                    _INSUFFICIENT_CORPUS
                    + f": no readable frame for {label} (concurrent prune)")
            tname = found_tname
            self.assertIsNotNone(full, f"{tname} not found on {label} frame")
            roi = (max(0, full.x - 15), max(0, full.y - 15),
                   full.x + full.w + 15, full.y + full.h + 15)
            hit = vision.find(img, tname, roi=roi)
            self.assertIsNotNone(hit, f"{tname} missed inside its ROI")
            self.assertEqual((hit.x, hit.y), (full.x, full.y))
            self.assertEqual(hit.center, full.center)
            checked += 1
        self.assertGreaterEqual(checked, 5)

    def test_roi_smaller_than_template_and_clamping(self):
        vision = Vision(TEMPLATES)
        img = np.zeros((949, 1435, 3), dtype=np.uint8)
        # ROI smaller than the template: None, never an exception.
        self.assertIsNone(vision.find(img, "ge_interface", roi=(0, 0, 10, 10)))
        # Wildly out-of-bounds ROI clamps instead of wrapping/raising.
        self.assertIsNone(vision.find(img, "ge_interface",
                                      roi=(-5000, -5000, 99999, 99999)))


@unittest.skipUnless(STATES.exists(), "real debug/states corpus not present")
class CorpusEquivalenceTest(unittest.TestCase):
    def test_new_detect_agrees_with_label_and_is_fast(self):
        by_label = _label_files()
        if not by_label:
            raise unittest.SkipTest(_INSUFFICIENT_CORPUS + ": no labeled frames")
        available = sum(min(6, len(by_label.get(label) or []))
                        for label in LABEL_EXPECTED)
        if available < 31:
            raise unittest.SkipTest(
                _INSUFFICIENT_CORPUS
                + f": only {available} frames available (< 31 required)")
        client = _bare_client()
        times = []
        total = ok = 0
        unreadable = 0
        critical_total = critical_ok = 0
        for label, expected in LABEL_EXPECTED.items():
            # Newest frames per label: older captures predating the
            # 2026-12-26 search-prompt ROI widening can carry the stale
            # filename label ge_open/ge_setup while showing GE_SEARCH
            # with a long query.  Newest-first keeps the check on the
            # current detector/layout (and avoids those pre-fix labels
            # surfacing from the 120-min TTL front as old files prune).
            for f in (by_label.get(label) or [])[-6:]:
                img = cv2.imread(str(f))
                if img is None:
                    unreadable += 1
                    continue
                t0 = time.perf_counter()
                state, _matches = client.detect(img)
                times.append(time.perf_counter() - t0)
                total += 1
                if state is expected:
                    ok += 1
                if label in CRITICAL_LABELS:
                    critical_total += 1
                    if state is expected:
                        critical_ok += 1
        if total <= 30 and unreadable:
            raise unittest.SkipTest(
                _INSUFFICIENT_CORPUS
                + f": {unreadable} frame(s) missing/unreadable (concurrent prune),"
                f" only {total} readable")
        self.assertGreater(total, 30)
        mean = statistics.mean(times)
        print(f"  [session-flow] new detect mean={mean:.3f}s "
              f"max={max(times):.3f}s over {total} corpus frames")
        self.assertLess(mean, 0.4)
        self.assertGreaterEqual(ok / total, 0.995)
        self.assertEqual(critical_ok, critical_total,
                         "critical login/PIN/setup-ready/GE_OPEN labels must be 100%")

    def test_new_detect_matches_old_full_frame_logic(self):
        by_label = _label_files()
        vision = Vision(TEMPLATES)
        client = _bare_client()
        picks: list[Path] = []
        for label in ("login_disconnect", "ge_pin", "ge_open",
                      "ge_setup_ready", "ge_setup", "ge_entry", "unknown"):
            picks.extend((by_label.get(label) or [])[-2:])
        # Login screens that live outside debug/states/.
        for rel in ("flipper/debug/frame_login2.png",        # login_play
                    "flipper/debug/frame_login_world.png"):  # login_splash
            p = REPO / rel
            if p.exists():
                picks.append(p)
        by_label = _label_files()
        if not by_label and len(picks) < 10:
            raise unittest.SkipTest(_INSUFFICIENT_CORPUS + ": no labeled frames")
        if len(picks) < 10:
            raise unittest.SkipTest(
                _INSUFFICIENT_CORPUS + f": only {len(picks)} picks (< 10 required)")
        agree = 0
        readable = 0
        unreadable = 0
        for f in picks:
            img = cv2.imread(str(f))
            if img is None:
                unreadable += 1
                continue
            readable += 1
            old = _old_detect(vision, img)
            new, _m = client.detect(img)
            if old is new:
                agree += 1
            else:
                self.fail(f"detect mismatch on {f.name}: old={old.value} new={new.value}")
        if readable < 10 and unreadable:
            raise unittest.SkipTest(
                _INSUFFICIENT_CORPUS
                + f": only {readable} readable pick(s) after pruning")
        self.assertEqual(agree, readable)


def _nav_client(observed, vision=None):
    client = object.__new__(GEClient)
    client.capture = object()
    client.input = SimpleNamespace(dry_run=False,
                                   assert_not_panicked=lambda: None)
    client._assert_not_panicked = lambda: None
    clicks: list[tuple[int, int]] = []
    client.click_frame = lambda x, y: clicks.append((int(x), int(y)))
    client._sleep = lambda seconds: None
    client._observed_state = observed
    failures: list[str] = []
    client.save_failure = lambda tag, detail="", frame=None: failures.append(str(tag))
    if vision is not None:
        client.vision = vision
    return client, clicks, failures


class DialogueNavigationTest(unittest.TestCase):
    def test_dialogue_continue_clicked_then_ge_open(self):
        m = Match("dialogue_continue", 0.99, 400, 820, 260, 26)
        seq = iter([(State.UNKNOWN, None, {"dialogue_continue": m}),
                    (State.GE_OPEN, None, {})])
        client, clicks, failures = _nav_client(lambda: next(seq))
        self.assertTrue(client._navigate_to_ge_open(pin=None))
        self.assertEqual(clicks, [m.center])
        self.assertNotIn("ensure_ge_open_unknown_modal", failures)

    def test_clerk_trade_line_clicked_then_ge_open(self):
        m = Match("clerk_trade_line", 0.97, 250, 730, 425, 51)
        seq = iter([(State.UNKNOWN, None, {"clerk_trade_line": m}),
                    (State.GE_OPEN, None, {})])
        client, clicks, failures = _nav_client(lambda: next(seq))
        self.assertTrue(client._navigate_to_ge_open(pin=None))
        self.assertEqual(clicks, [m.center])
        self.assertNotIn("ensure_ge_open_unknown_modal", failures)

    def test_dialogue_via_direct_find_when_matches_lacks_it(self):
        m = Match("dialogue_continue", 0.99, 400, 820, 260, 26)
        frame = np.zeros((949, 1435, 3), dtype=np.uint8)
        fake_vision = SimpleNamespace(
            find=lambda fr, name, **kw: m if name == "dialogue_continue" else None)
        seq = iter([(State.UNKNOWN, frame, {}), (State.GE_OPEN, None, {})])
        client, clicks, failures = _nav_client(lambda: next(seq),
                                               vision=fake_vision)
        self.assertTrue(client._navigate_to_ge_open(pin=None))
        self.assertEqual(clicks, [m.center])

    def test_dialogue_click_budget_caps(self):
        m = Match("dialogue_continue", 0.99, 400, 820, 260, 26)
        client, clicks, failures = _nav_client(
            lambda: (State.UNKNOWN, None, {"dialogue_continue": m}))
        self.assertFalse(client._navigate_to_ge_open(pin=None))
        self.assertEqual(len(clicks), 8)
        self.assertIn("ensure_ge_open_dialogue_stuck", failures)

    def test_non_dialogue_unknown_modal_still_refuses(self):
        m = Match("ge_empty_slot", 0.9, 120, 252, 180, 100)
        client, clicks, failures = _nav_client(
            lambda: (State.UNKNOWN, None, {"ge_empty_slot": m}))
        self.assertFalse(client._navigate_to_ge_open(pin=None))
        self.assertEqual(clicks, [])
        self.assertIn("ensure_ge_open_unknown_modal", failures)


class LoggedOutStaleGateTest(unittest.TestCase):
    def setUp(self):
        self.h = _revfixes.ReviewFixesTest(
            "test_logged_out_stale_bridge_enters_relogin")
        self.h.setUp()
        self.addCleanup(self.h.tearDown)
        # The harness Supervisor pins module-level Bridge account
        # (12345); restore unpinned so later test files that rely on
        # their own Bridge fixtures are not polluted.
        self.addCleanup(_ps.configure_bridge_account, None, None)

    def test_explicit_logout_stale_filtered(self):
        self.h.state = _revfixes.logged_out_state(stale=True)
        sup = self.h.make_sup(dry=True, candidates=[])
        self.assertEqual(sup._logged_out_trust_errors(self.h.state), [])

    def test_logged_in_stale_not_filtered(self):
        st = _revfixes.trusted_state()
        st["timestamp"] = _revfixes.NOW_MS() - 3600_000
        self.h.state = st
        sup = self.h.make_sup(dry=True, candidates=[])
        errs = sup._logged_out_trust_errors(st)
        self.assertTrue(any(e.startswith("stale bridge state:") for e in errs),
                        errs)


class _FakeLedger:
    def __init__(self):
        self.kv: dict[str, object] = {}
        self.closed = False

    def kv_set(self, key, value):
        self.kv[key] = value

    def kv_get(self, key, default=None):
        v = self.kv.get(key, default)
        return default if v is None else v

    def close(self):
        self.closed = True


class _FakeEnsureClient:
    def __init__(self, cfg):
        self.cfg = cfg
        self.closed = False
        self.capture = SimpleNamespace(grab=lambda: np.zeros((949, 1435, 3), np.uint8))

    def open(self):
        return True

    def close(self):
        self.closed = True

    def detect(self, frame):
        return (State.GE_OPEN, {})

    def _observed_state(self):
        return (State.GE_OPEN, None, {})

    def _pin_account_scope(self):
        return "acct:123"


class _FakeSupervisor:
    instances: list = []
    ensure_result = True
    ensure_exc = None

    def __init__(self, cfg, client, **kw):
        self.cfg, self.client = cfg, client
        self.ledger = _FakeLedger()
        self.kw = kw
        _FakeSupervisor.instances.append(self)

    def _ensure_open(self):
        if _FakeSupervisor.ensure_exc is not None:
            raise _FakeSupervisor.ensure_exc
        return _FakeSupervisor.ensure_result


def _ensure_ge_args(**over):
    base = {"timeout": 5.0, "reset_pin_lock": False, "pin_env": "OSRS_GE_PIN"}
    base.update(over)
    return SimpleNamespace(**base)


def _ensure_ge_cfg(dry_run):
    return SimpleNamespace(dry_run=dry_run, expected_account_hash=123,
                           expected_rsn=None)


class EnsureGeCliTest(unittest.TestCase):
    def setUp(self):
        _FakeSupervisor.instances = []
        _FakeSupervisor.ensure_result = True
        _FakeSupervisor.ensure_exc = None
        self.addCleanup(_ps.configure_bridge_account, None, None)

    def _run_live(self, cfg, args):
        out = io.StringIO()
        with mock.patch.object(main_mod, "GEClient", _FakeEnsureClient), \
                mock.patch.object(main_mod, "_live_lock",
                                  lambda live: contextlib.nullcontext()), \
                mock.patch("flipper.supervisor.Supervisor", _FakeSupervisor), \
                mock.patch("flipper.plugin_state.read_ge_bridge_state",
                           lambda *a, **k: {"loggedIn": True}), \
                contextlib.redirect_stdout(out):
            main_mod.cmd_ensure_ge(cfg, args)
        return out.getvalue()

    def test_scope_from_config_pins(self):
        self.assertEqual(main_mod._ensure_ge_scope(_ensure_ge_cfg(True)), "acct:123")
        cfg = SimpleNamespace(expected_account_hash=None, expected_rsn="Shrewd Jude")
        self.assertEqual(main_mod._ensure_ge_scope(cfg), "rsn:shrewd jude")
        cfg = SimpleNamespace(expected_account_hash=None, expected_rsn=None)
        self.assertEqual(main_mod._ensure_ge_scope(cfg), "default")

    def test_reset_pin_lock_kv_and_message(self):
        led = _FakeLedger()
        led.kv_set("pin_failures:acct:123", 2)
        led.kv_set("pin_locked:acct:123", True)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            main_mod._ensure_ge_reset_pin_lock(led, "acct:123")
        self.assertEqual(led.kv["pin_failures:acct:123"], 0)
        self.assertIs(led.kv["pin_locked:acct:123"], False)
        self.assertIn("reset local bot pin lock flag (operator --reset-pin-lock)",
                      out.getvalue())

    def test_dry_run_reports_without_supervisor(self):
        out = io.StringIO()
        with mock.patch.object(main_mod, "GEClient", _FakeEnsureClient), \
                mock.patch("flipper.plugin_state.read_ge_bridge_state",
                           lambda *a, **k: {"loggedIn": True}), \
                contextlib.redirect_stdout(out):
            main_mod.cmd_ensure_ge(_ensure_ge_cfg(True),
                                   _ensure_ge_args(reset_pin_lock=True))
        text = out.getvalue()
        self.assertIn("ensure-ge [dry-run]", text)
        self.assertIn("current state=ge_open", text)
        self.assertIn("kv untouched", text)
        self.assertEqual(_FakeSupervisor.instances, [])

    def test_live_success_resets_pin_and_reports_ok(self):
        out = self._run_live(_ensure_ge_cfg(False),
                             _ensure_ge_args(reset_pin_lock=True))
        self.assertIn("ensure-ge OK: GE_OPEN verified", out)
        self.assertIn("reset local bot pin lock flag (operator --reset-pin-lock)", out)
        self.assertEqual(len(_FakeSupervisor.instances), 1)
        led = _FakeSupervisor.instances[0].ledger
        self.assertEqual(led.kv["pin_failures:acct:123"], 0)
        self.assertIs(led.kv["pin_locked:acct:123"], False)
        self.assertTrue(led.closed)

    def test_live_without_reset_flag_leaves_kv_untouched(self):
        self._run_live(_ensure_ge_cfg(False), _ensure_ge_args())
        led = _FakeSupervisor.instances[0].ledger
        self.assertNotIn("pin_locked:acct:123", led.kv)
        self.assertTrue(led.closed)

    def test_live_failure_exits_1_with_last_state(self):
        _FakeSupervisor.ensure_result = False
        out = io.StringIO()
        with mock.patch.object(main_mod, "GEClient", _FakeEnsureClient), \
                mock.patch.object(main_mod, "_live_lock",
                                  lambda live: contextlib.nullcontext()), \
                mock.patch("flipper.supervisor.Supervisor", _FakeSupervisor), \
                mock.patch("flipper.plugin_state.read_ge_bridge_state",
                           lambda *a, **k: {"loggedIn": True}), \
                contextlib.redirect_stdout(out):
            with self.assertRaises(SystemExit) as cm:
                main_mod.cmd_ensure_ge(_ensure_ge_cfg(False),
                                       _ensure_ge_args(timeout=0.2))
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("ensure-ge FAILED", out.getvalue())
        self.assertIn("last_state=ge_open", out.getvalue())

    def test_panic_halt_propagates_and_closes(self):
        _FakeSupervisor.ensure_exc = PanicHalt("F9 panic")
        with mock.patch.object(main_mod, "GEClient", _FakeEnsureClient) as GC, \
                mock.patch.object(main_mod, "_live_lock",
                                  lambda live: contextlib.nullcontext()), \
                mock.patch("flipper.supervisor.Supervisor", _FakeSupervisor), \
                mock.patch("flipper.plugin_state.read_ge_bridge_state",
                           lambda *a, **k: {"loggedIn": True}):
            with self.assertRaises(PanicHalt):
                main_mod.cmd_ensure_ge(_ensure_ge_cfg(False), _ensure_ge_args())
        # client close was attempted via a fresh instance flag on the class
        self.assertTrue(_FakeSupervisor.instances[0].ledger.closed)


if __name__ == "__main__":
    unittest.main()
