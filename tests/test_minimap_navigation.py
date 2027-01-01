"""Offline tests for minimap GE-octagon detection and walking clicks."""
from __future__ import annotations

import math
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flipper import minimap  # noqa: E402
from flipper.ge import GEClient, State  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
REAL_UNKNOWN = (REPO / "flipper" / "debug" / "states" /
                "state_20261231T214915452440Z_00018157_unknown.png")
LOGIN_FRAME = (REPO / "flipper" / "debug" / "states" /
               "state_20261231T214846744833Z_00018154_login_play.png")

W, H = 1435, 949
CX, CY = 1146, 196


def build_frame(offset=None, *, sides=range(8), icons=True,
                white=(235, 235, 235), extra_dots=0, icon_rot=0.0):
    frame = np.full((H, W, 3), 25, np.uint8)
    cv2.circle(frame, (CX, CY), 128, (126, 135, 135), -1)
    cv2.ellipse(frame, (CX + 40, CY + 70), (70, 40), 0, 0, 360,
                (90, 140, 160), -1)
    cv2.circle(frame, (CX - 60, CY - 50), 35, (115, 140, 150), -1)
    yy, xx = np.ogrid[:H, :W]
    clip = (xx - CX) ** 2 + (yy - CY) ** 2 < 123 ** 2
    if offset is not None:
        ox, oy = CX + offset[0], CY + offset[1]
        layer = np.zeros_like(frame)
        rv = 69.0 / math.cos(math.radians(22.5))
        pts = []
        for k in range(8):
            ang = math.radians(22.5 + 45 * k)
            pts.append((int(round(ox + rv * math.cos(ang))),
                        int(round(oy + rv * math.sin(ang)))))
        for k in sides:
            cv2.line(layer, pts[k], pts[(k + 1) % 8], white, 1,
                     cv2.LINE_AA)
        m = clip & (layer.max(axis=2) > 40)
        frame[m] = layer[m]
    if icons:
        for ang, dist in ((0, 60), (90, 50), (210, 70), (300, 80)):
            ang += icon_rot
            ix = int(round(CX + dist * math.cos(math.radians(ang))))
            iy = int(round(CY + dist * math.sin(math.radians(ang))))
            cv2.circle(frame, (ix, iy), 12, (30, 80, 200), -1)
            cv2.circle(frame, (ix, iy), 8, (240, 240, 240), -1)
            cv2.circle(frame, (ix, iy), 12, (20, 20, 20), 2)
    if extra_dots:
        rng = np.random.default_rng(1234)
        for _ in range(extra_dots):
            x = int(rng.integers(CX - 105, CX + 105))
            y = int(rng.integers(CY - 105, CY + 105))
            if (x - CX) ** 2 + (y - CY) ** 2 < 110 ** 2:
                cv2.circle(frame, (x, y), 2, (240, 240, 240), -1)
    return frame


class MinimapDetectionTests(unittest.TestCase):
    def test_locate_minimap_synthetic_and_absent(self):
        geo = minimap.locate_minimap(build_frame())
        self.assertIsNotNone(geo)
        self.assertLessEqual(abs(geo.cx - CX), 2)
        self.assertLessEqual(abs(geo.cy - CY), 2)
        self.assertGreaterEqual(geo.radius, 120)
        self.assertIsNone(minimap.locate_minimap(build_frame(offset=None)
                                                 * 0))
        blank = np.zeros((H, W, 3), np.uint8)
        self.assertIsNone(minimap.locate_minimap(blank))
        if LOGIN_FRAME.exists():
            img = cv2.imread(str(LOGIN_FRAME))
            self.assertIsNone(minimap.locate_minimap(img))

    def test_detects_octagon_at_offsets_despite_icons(self):
        for off in ((0, 0), (20, 15), (-40, 30), (60, -50), (-85, 20),
                    (0, -80), (80, 80), (-100, -50), (0, 105), (115, 0)):
            frame = build_frame(off)
            found = minimap.find_ge(frame)
            self.assertIsNotNone(found, off)
            oct_, geo = found
            self.assertLessEqual(abs(oct_.cx - (CX + off[0])), 1.5, off)
            self.assertLessEqual(abs(oct_.cy - (CY + off[1])), 1.5, off)
            self.assertGreaterEqual(oct_.score, minimap.MIN_SCORE, off)
            self.assertGreaterEqual(oct_.visible, 55, off)

    def test_icon_movement_does_not_affect_octagon_detection(self):
        frame_a = build_frame((30, 20), icon_rot=0.0)
        frame_b = build_frame((30, 20), icon_rot=73.0)
        found_a = minimap.find_ge(frame_a)
        found_b = minimap.find_ge(frame_b)
        self.assertIsNotNone(found_a)
        self.assertIsNotNone(found_b)
        self.assertEqual((found_a[0].cx, found_a[0].cy),
                         (found_b[0].cx, found_b[0].cy))
        self.assertLessEqual(abs(found_a[0].cx - (CX + 30)), 1.5)
        self.assertLessEqual(abs(found_a[0].cy - (CY + 20)), 1.5)

    def test_no_octagon_no_false_positive(self):
        frame = build_frame(offset=None, extra_dots=40)
        geo = minimap.locate_minimap(frame)
        self.assertIsNotNone(geo)
        self.assertIsNone(minimap.detect_ge_octagon(frame, geo))
        # Rotated octagon is not the GE outline (map is north-up only).
        angled = build_frame(offset=(20, 15), sides=[0, 2, 4, 6])
        self.assertIsNone(minimap.find_ge(angled))

    def test_real_ingame_frame_detects_ge_octagon(self):
        if not REAL_UNKNOWN.exists():
            self.skipTest("real in-game state frame not present")
        img = cv2.imread(str(REAL_UNKNOWN))
        found = minimap.find_ge(img)
        self.assertIsNotNone(found)
        oct_, geo = found
        self.assertGreaterEqual(oct_.score, minimap.MIN_SCORE)
        self.assertLess(minimap.octagon_distance(oct_, geo), 90)
        self.assertIsNotNone(minimap.minimap_walk_click(oct_, geo))

    def test_walk_click_clamps_and_stops_near_center(self):
        geo = minimap.MinimapGeometry(1146, 196, 134)
        far = minimap.GeOctagon(1146 + 300, 196, 0.9, 300, 69.0)
        pt = minimap.minimap_walk_click(far, geo)
        self.assertIsNotNone(pt)
        self.assertEqual(pt, (1146 + 100, 196))
        near = minimap.GeOctagon(1146 + 10, 196, 0.9, 300, 69.0)
        self.assertIsNone(minimap.minimap_walk_click(near, geo))
        # Result is always safely inside the minimap disk.
        for dx, dy in ((50, 50), (-200, -200), (0, 0)):
            oct_ = minimap.GeOctagon(1146 + dx, 196 + dy, 0.9, 300, 69.0)
            p = minimap.minimap_walk_click(oct_, geo)
            if p is None:
                continue
            self.assertLessEqual(
                math.hypot(p[0] - geo.cx, p[1] - geo.cy), 100.0 + 1e-6)


class MinimapNavigationIntegrationTests(unittest.TestCase):
    def _client(self, frames):
        client = object.__new__(GEClient)
        client.capture = SimpleNamespace(grab=lambda: frames[0])
        client.input = SimpleNamespace(
            dry_run=False, verify_foreground=lambda: None,
            assert_not_panicked=lambda: None)
        client._assert_not_panicked = lambda: None
        client._sleep = lambda seconds: None
        client.save_failure = lambda *a, **k: None
        client._member_upsell_visible = lambda frame: False
        client._bridge_fresh_logged_in = lambda bridge: True
        client._read_bridge_safe = lambda: {"loggedIn": True,
                                            "gameState": "LOGGED_IN"}
        client._fast_world_or_dialogue_state = (
            lambda frame: (State.GE_OPEN, {}))
        client._camera_raised_for_login = False
        client.last_ensure_failure_reason = ""
        client.last_ensure_pin_presented = False
        client.last_relogin_failure_reason = ""
        client._hover_deadline = None
        client._pin_hard_stop = False
        # First outer observation: world view (UNKNOWN); after the walk
        # click + poll sees GE_OPEN and exits.
        obs = iter([(State.UNKNOWN, frames[0], {}),
                    (State.GE_OPEN, frames[0], {})])
        client._observed_state = lambda: next(obs)
        clicks = []
        client.click_frame = lambda x, y: clicks.append((int(x), int(y)))
        return client, clicks

    def test_unknown_world_clicks_minimap_toward_ge_octagon(self):
        frame = build_frame((60, 45))
        client, clicks = self._client([frame])
        ok = client._navigate_to_ge_open(pin=None)
        self.assertTrue(ok)
        self.assertEqual(clicks, [(CX + 60, CY + 45)])

    def test_walk_click_is_bounded_and_clamped(self):
        frame = build_frame((115, 0))
        client, clicks = self._client([frame])
        ok = client._navigate_to_ge_open(pin=None)
        self.assertTrue(ok)
        self.assertEqual(len(clicks), 1)
        self.assertEqual(clicks[0], (CX + 100, CY))


if __name__ == "__main__":
    unittest.main()
