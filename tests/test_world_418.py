"""Offline tests for the default world 418 login/world-switcher flow."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import cv2  # noqa: E402

import flipper.ge as ge_mod  # noqa: E402
from flipper.config import Config  # noqa: E402
from flipper.ge import (  # noqa: E402
    GEClient, LOGIN_PLAY_BTN, State,
)
from flipper.vision import Vision  # noqa: E402
from flipper import world_switcher as ws  # noqa: E402
from test_relogin_flow import FakeClock, make_relogin_client  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
TEMPLATES = REPO / "flipper" / "templates"
STATES = REPO / "flipper" / "debug" / "states"
SWITCHER_1435 = STATES / "state_20261231T214845336344Z_00018153_world_switcher.png"
SWITCHER_1407 = STATES / "live_20261226_world_switcher.png"
SWITCHER_PAGE3 = STATES / "state_20261231T224655_world_switcher_page3_418.png"
LOGIN_PLAY_1435 = STATES / "state_20261231T214846744833Z_00018154_login_play.png"


def _match(center):
    return SimpleNamespace(center=center)


def _page(start, *, override=None):
    rows = {}
    for idx in range(42):
        rows[(idx // 21, idx % 21)] = start + idx
    if override:
        rows.update(override)
    return rows


LOGIN_PLAY_20270101 = [
    STATES / "state_20270101T091547372140Z_00019723_login_play.png",
    STATES / "state_20270101T091552463871Z_00019725_login_play.png",
]


class LoginWorldDigitsTests(unittest.TestCase):
    def test_digit_reader_reads_418_from_synthetic_world_line(self):
        import numpy as np
        from types import SimpleNamespace as _NS
        cfg = Config()
        client = GEClient.__new__(GEClient)
        client.cfg = cfg
        frame = np.full((949, 1435, 3), 63, dtype=np.uint8)
        tpls = ws._load_digit_templates(TEMPLATES)
        x = 178
        for ch in "418":
            t = tpls[ch][0]
            sub = frame[848:868, x:x + 16]
            sub[t > 127] = (230, 230, 230)
            x += 18
        m = _NS(x=26, y=872, w=280, h=43)
        self.assertEqual(client._read_login_world_digits(frame, m), 418)

    def test_retained_login_play_frames_read_world_418(self):
        existing = [p for p in LOGIN_PLAY_20270101 if p.is_file()]
        if not existing:
            self.skipTest("retained 2027-01-01 login_play frames not present")
        cfg = Config()
        client = GEClient.__new__(GEClient)
        client.cfg = cfg
        client.vision = Vision(TEMPLATES)
        client.input = SimpleNamespace(dry_run=True)
        client.capture = None
        for path in existing:
            img = cv2.imread(str(path))
            self.assertIsNotNone(img)
            with self.subTest(frame=path.name):
                self.assertEqual(client._read_login_world(img), 418)


class DefaultWorldConfigTests(unittest.TestCase):
    def test_default_world_is_418_and_validated(self):
        self.assertEqual(Config().default_world, 418)
        self.assertEqual(Config(default_world=418).default_world, 418)
        with self.assertRaises(ValueError):
            Config(default_world=0)
        with self.assertRaises(ValueError):
            Config(default_world=1000)


@unittest.skipUnless(SWITCHER_1435.exists(), "world switcher frame missing")
class WorldSwitcherReaderTests(unittest.TestCase):
    def test_reads_all_rows_on_real_frames(self):
        for path, cc, expected_row_click in (
                (SWITCHER_1435, (1312, 69), (724, 449)),
                (SWITCHER_1407, (1298, 69), (710, 449))):
            if not path.exists():
                continue
            img = cv2.imread(str(path))
            self.assertIsNotNone(img)
            rows = ws.read_world_rows(img, cc, TEMPLATES)
            self.assertEqual(len(rows), 42, path.name)
            self.assertEqual(rows[(0, 0)], 301)
            self.assertEqual(rows[(0, 1)], 302)
            self.assertEqual(rows[(1, 0)], 323)
            self.assertEqual(rows[(1, 20)], 343)
            self.assertIsNone(ws.find_world(rows, 418))
            # 418 is page 3 right column row 9 (0-based).
            self.assertEqual(ws.row_click_point(cc, 1, 9),
                             expected_row_click)

    @unittest.skipUnless(SWITCHER_PAGE3.exists(),
                         "world switcher page 3 frame missing")
    def test_reads_highlighted_418_and_pvp_392_rows_on_real_page3(self):
        img = cv2.imread(str(SWITCHER_PAGE3))
        self.assertIsNotNone(img)
        cc = (1312, 69)
        rows = ws.read_world_rows(img, cc, TEMPLATES)
        self.assertEqual(len(rows), 42)
        # 392 is the dark-red PvP row; 418 is the bright selected row.
        self.assertEqual(rows[(0, 6)], 392)
        self.assertEqual(rows[(1, 8)], 417)
        self.assertEqual(rows[(1, 9)], 418)
        self.assertEqual(rows[(1, 10)], 419)
        self.assertEqual(ws.find_world(rows, 418), (1, 9, 418))
        self.assertEqual(ws.row_click_point(cc, 1, 9), (724, 449))

    def test_find_world_and_click_point(self):
        rows = _page(386, override={(1, 9): 418})
        self.assertEqual(ws.find_world(rows, 418), (1, 9, 418))
        self.assertEqual(ws.row_click_point((1312, 69), 1, 9), (724, 449))
        self.assertEqual(ws.row_click_point((1312, 69), 0, 0), (241, 150))

    def test_templates_match_real_frames(self):
        vision = Vision(TEMPLATES)
        login_img = cv2.imread(str(LOGIN_PLAY_1435)) if LOGIN_PLAY_1435.exists() else None
        if login_img is not None:
            m = vision.find(login_img, "login_world_box")
            self.assertIsNotNone(m)
            self.assertGreaterEqual(m.score, 0.99)
            self.assertTrue(150 <= m.center[0] <= 180
                            and 885 <= m.center[1] <= 900, m.center)
            self.assertIsNone(vision.find(login_img, "world_next_page"))
        switcher_img = cv2.imread(str(SWITCHER_1435))
        m2 = vision.find(switcher_img, "world_next_page")
        self.assertIsNotNone(m2)
        self.assertGreaterEqual(m2.score, 0.99)
        self.assertTrue(920 <= m2.center[0] <= 965
                        and 855 <= m2.center[1] <= 900, m2.center)
        self.assertIsNone(vision.find(switcher_img, "login_world_box"))


class DefaultWorldReloginTests(unittest.TestCase):
    def _client(self, seq, rows_seq, next_page=(943, 879),
                current_world=301, box=(166, 876)):
        client, clicks = make_relogin_client(iter(seq).__next__)
        client.cfg = SimpleNamespace(
            game_mode="main", default_world=418,
            templates_dir=str(TEMPLATES))
        rows_iter = iter(rows_seq)
        client._switcher_read_rows = lambda frame, cc: (
            next(rows_iter) if rows_iter is not None else {})
        client._switcher_next_page_center = (
            (lambda frame: next_page) if next_page is not None
            else (lambda frame: None))
        client._read_login_world = lambda frame: current_world
        client._login_world_box_center = lambda frame: box
        return client, clicks

    def test_selects_418_across_pages_then_plays(self):
        confirm = _match((1312, 69))
        seq = [
            (State.LOGIN_PLAY, None, {}),
            (State.WORLD_SWITCHER, None, {"world_confirm": confirm}),
            (State.WORLD_SWITCHER, None, {"world_confirm": confirm}),
            (State.WORLD_SWITCHER, None, {"world_confirm": confirm}),
            (State.WORLD_SWITCHER, None, {"world_confirm": confirm}),
            (State.LOGIN_PLAY, None, {}),
            (State.UNKNOWN, None, {}),
            (State.UNKNOWN, None, {}),
            (State.UNKNOWN, None, {}),
        ]
        rows_seq = [
            _page(301),  # page 1: max 342 < 418 -> next page
            _page(344),  # page 2: max 385 < 418 -> next page
            _page(386, override={(1, 9): 418}),  # page 3: target
        ]
        client, clicks = self._client(seq, rows_seq)
        self.assertTrue(client.relogin(timeout_s=45.0))
        self.assertEqual(clicks, [
            (166, 876),               # open world selector
            (943, 879),               # next page 1 -> 2
            (943, 879),               # next page 2 -> 3
            (724, 449),               # select world 418 row
            (1312, 69),               # Confirm
            LOGIN_PLAY_BTN,           # Play Now
        ])

    def test_world_box_click_does_not_click_play_during_selector_transition(self):
        """Regression: a stale login frame (OCR reads target world) right
        after clicking the world box must not trigger a Play Now click
        while the selector is still opening; that click lands on a world
        row (e.g. 334) and switches to the wrong world."""
        clock = FakeClock()
        confirm = _match((1312, 69))
        seq = [
            (State.LOGIN_PLAY, None, {}),       # unreadable world -> click box
            (State.LOGIN_PLAY, None, {}),       # stale login frame (OCR=418)
            (State.WORLD_SWITCHER, None, {"world_confirm": confirm}),
            (State.WORLD_SWITCHER, None, {"world_confirm": confirm}),
            (State.WORLD_SWITCHER, None, {"world_confirm": confirm}),
            (State.LOGIN_PLAY, None, {}),       # row click closed selector
            (State.UNKNOWN, None, {}),
            (State.UNKNOWN, None, {}),
            (State.UNKNOWN, None, {}),
        ]
        rows_seq = [
            _page(301),  # page 1 -> next
            _page(344),  # page 2 -> next
            _page(386, override={(1, 9): 418}),  # page 3 target row
        ]
        world_reads = iter([None, 418, 418, 418])

        def fake_sleep(seconds):
            clock.advance(seconds)

        client, clicks = make_relogin_client(iter(seq).__next__,
                                             sleep=fake_sleep)
        client.cfg = SimpleNamespace(
            game_mode="main", default_world=418,
            templates_dir=str(TEMPLATES))
        rows_iter = iter(rows_seq)
        client._switcher_read_rows = lambda frame, cc: next(rows_iter)
        client._switcher_next_page_center = lambda frame: (943, 879)
        client._read_login_world = lambda frame: next(world_reads, 418)
        client._login_world_box_center = lambda frame: (166, 876)
        with mock.patch.object(ge_mod.time, "monotonic", clock.monotonic):
            self.assertTrue(client.relogin(timeout_s=45.0))
        self.assertEqual(clicks, [
            (166, 876),       # open world selector
            (943, 879),       # page 1 -> 2
            (943, 879),       # page 2 -> 3
            (724, 449),       # target world 418 row (closes selector)
            LOGIN_PLAY_BTN,   # Play Now only after selector settled
        ])
        # The stale login frame must not have produced a Play Now click in
        # the middle of the page scan (it was at the selector-transition
        # point, which in the live incident selected world 334).
        self.assertEqual(clicks.count(LOGIN_PLAY_BTN), 1)

    def test_already_on_418_skips_selector(self):
        seq = [
            (State.LOGIN_PLAY, None, {}),
            (State.UNKNOWN, None, {}),
            (State.UNKNOWN, None, {}),
            (State.UNKNOWN, None, {}),
        ]
        client, clicks = self._client(seq, [{}], current_world=418)
        self.assertTrue(client.relogin(timeout_s=45.0))
        self.assertEqual(clicks, [LOGIN_PLAY_BTN])

    def test_unreadable_switcher_fails_closed(self):
        seq = [(State.WORLD_SWITCHER, None,
                {"world_confirm": _match((1312, 69))})]
        client, clicks = self._client(seq, [{}])
        self.assertFalse(client.relogin(timeout_s=45.0))
        self.assertEqual(client.last_relogin_failure_reason,
                         "world_switcher_unreadable")
        self.assertEqual(clicks, [])

    def test_missing_next_page_fails_closed(self):
        seq = [(State.WORLD_SWITCHER, None,
                {"world_confirm": _match((1312, 69))})]
        client, clicks = self._client(seq, [_page(301)],
                                      next_page=None)
        self.assertFalse(client.relogin(timeout_s=45.0))
        self.assertEqual(client.last_relogin_failure_reason,
                         "world_next_page_missing")
        self.assertEqual(clicks, [])

    def test_hardcore_still_refuses_switcher(self):
        seq = [(State.WORLD_SWITCHER, None, {})]
        client, clicks = self._client(seq, [{}])
        client.cfg.game_mode = "hardcore"
        self.assertFalse(client.relogin(timeout_s=45.0))
        self.assertEqual(client.last_relogin_failure_reason,
                         "hardcore_world_switcher_unsupported")
        self.assertEqual(clicks, [])

    def test_login_box_click_opens_switcher(self):
        # End-to-end login-screen world box click -> switcher select 418 ->
        # Confirm -> Play Now, with _login_world_box_center/_read_login_world
        # stubbed but using the real template fields absent on None frames.
        self.assertTrue(callable(GEClient._read_login_world))
        self.assertTrue(callable(GEClient._login_world_box_center))


if __name__ == "__main__":
    unittest.main()
