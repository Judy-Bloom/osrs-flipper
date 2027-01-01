"""Minimap geometry + Grand Exchange octagon detection.

The OSRS minimap is fixed north-up and centred on the player.  The
Grand Exchange plaza has a distinctive white octagonal wall outline
(axis-aligned plus 45-degree sides) that is always drawn in the same
pixel size on the minimap; map icons are drawn on top and can obscure
parts of it, and icons move relative to the player as the character
walks, so detection uses the octagon lines rather than icon positions.

Pure computer-vision helpers only: no input is ever sent from here.
"""
from __future__ import annotations

from dataclasses import dataclass
import math

import cv2
import numpy as np


@dataclass(frozen=True)
class MinimapGeometry:
    cx: int
    cy: int
    radius: int


@dataclass(frozen=True)
class GeOctagon:
    cx: float
    cy: float
    score: float
    visible: float
    apothem: float


# Calibrated on the 1435x949 live frame; the detected minimap disk
# radius (about 132 px) scales the octagon template for other sizes.
MINIMAP_REF_RADIUS = 132.0
GE_APOTHEM_REF = 69.0
INNER_RADIUS_MARGIN = 14
WHITE_MIN = 140
MIN_SCORE = 0.50
MIN_VISIBLE_WEIGHT = 55.0
MAX_CENTER_EXTRA = 25.0
CLICK_RADIUS = 100.0
STOP_RADIUS = 28.0


def locate_minimap(frame) -> MinimapGeometry | None:
    """Find the circular minimap in the upper-right HUD.

    The map interior is a bright, roughly circular connected region
    surrounded by the dark HUD frame.  Returns None when no minimap is
    visible (login/world-switcher/modals) or the shape is unexpected.
    """
    try:
        if frame is None or getattr(frame, "ndim", 0) != 3:
            return None
        h, w = frame.shape[:2]
        if h < 200 or w < 300:
            return None
        x0 = int(w * 0.55)
        y1 = min(h, int(h * 0.45))
        roi = frame[0:y1, x0:w]
        if roi.size == 0:
            return None
        gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
        mask = (gray > 80).astype(np.uint8)
        n, _lab, stats, _cent = cv2.connectedComponentsWithStats(mask, 8)
        lo = max(80, int(h * 0.13))
        hi = int(h * 0.42)
        best = None
        for i in range(1, n):
            x, y, bw, bh, area = [int(v) for v in stats[i]]
            if bw < lo or bh < lo or bw > hi or bh > hi:
                continue
            if area < int(h * h * 0.012):
                continue
            aspect = bw / float(max(1, bh))
            if not (0.72 <= aspect <= 1.38):
                continue
            if best is None or area > best[0]:
                best = (area, x, y, bw, bh)
        if best is None:
            return None
        _area, x, y, bw, bh = best
        cx = x0 + x + bw / 2.0
        cy = y + bh / 2.0
        radius = max(bw, bh) / 2.0 + 1.0
        return MinimapGeometry(cx=int(round(cx)), cy=int(round(cy)),
                               radius=int(round(radius)))
    except Exception:
        return None


def _octagon_template(apothem: float) -> np.ndarray:
    size = 2 * int(apothem * 1.12) + 9
    c = size // 2
    tpl = np.zeros((size, size), np.uint8)
    rv = apothem / np.cos(np.radians(22.5))
    pts = []
    for k in range(8):
        ang = np.radians(22.5 + 45.0 * k)
        pts.append([int(round(c + rv * np.cos(ang))),
                    int(round(c + rv * np.sin(ang)))])
    cv2.polylines(tpl, [np.array(pts, np.int32)], True, 255, 1,
                  lineType=cv2.LINE_AA)
    return (tpl.astype(np.float32) / 255.0)


def detect_ge_octagon(frame, geometry: MinimapGeometry | None = None, *,
                      min_score: float = MIN_SCORE,
                      min_visible: float = MIN_VISIBLE_WEIGHT) -> GeOctagon | None:
    """Detect the GE white octagon outline on the minimap."""
    try:
        if frame is None or getattr(frame, "ndim", 0) != 3:
            return None
        geo = geometry or locate_minimap(frame)
        if geo is None:
            return None
        h, w = frame.shape[:2]
        half = int(geo.radius) + 45
        x0 = max(0, geo.cx - half)
        y0 = max(0, geo.cy - half)
        x1 = min(w, geo.cx + half + 1)
        y1 = min(h, geo.cy + half + 1)
        if x1 - x0 < 50 or y1 - y0 < 50:
            return None
        roi = frame[y0:y1, x0:x1]
        b = roi[:, :, 0].astype(np.int16)
        g = roi[:, :, 1].astype(np.int16)
        r = roi[:, :, 2].astype(np.int16)
        yy, xx = np.ogrid[0:roi.shape[0], 0:roi.shape[1]]
        lcx = geo.cx - x0
        lcy = geo.cy - y0
        dist = np.sqrt((xx - lcx) ** 2 + (yy - lcy) ** 2)
        inner = dist < (geo.radius - INNER_RADIUS_MARGIN)
        white = ((b >= WHITE_MIN) & (g >= WHITE_MIN)
                 & (r >= WHITE_MIN) & inner).astype(np.float32)
        disk = inner.astype(np.float32)
        # Minimap zoom is fixed; the GE octagon apothem is ~69 px.
        base_a = GE_APOTHEM_REF
        best = None
        for d_a in (-0.75, 0.0, 0.75):
            A = base_a + d_a
            tpl = _octagon_template(A)
            anchor = (tpl.shape[1] // 2, tpl.shape[0] // 2)
            hits = cv2.filter2D(white, -1, tpl, anchor=anchor,
                                borderType=cv2.BORDER_CONSTANT)
            vis = cv2.filter2D(disk, -1, tpl, anchor=anchor,
                               borderType=cv2.BORDER_CONSTANT)
            npix = float((tpl > 0.5).sum())
            min_vis = max(min_visible, 0.16 * npix)
            score_map = np.where(vis >= min_vis,
                                 hits / np.maximum(vis, 1.0), 0.0)
            cd = np.sqrt((xx - lcx) ** 2 + (yy - lcy) ** 2)
            score_map[cd > (geo.radius + MAX_CENTER_EXTRA)] = 0.0
            idx = np.unravel_index(int(np.argmax(score_map)),
                                   score_map.shape)
            sc = float(score_map[idx])
            if best is None or sc > best[0]:
                best = (sc, idx[0], idx[1],
                        float(hits[idx]), float(vis[idx]), A,
                        float(npix), float(min_vis))
        if best is None:
            return None
        sc, iy, ix, ht, vs, A, npix, min_vis = best
        if sc < float(min_score) or vs < max(float(min_visible), min_vis):
            return None
        return GeOctagon(cx=float(x0 + ix), cy=float(y0 + iy),
                         score=sc, visible=vs, apothem=A)
    except Exception:
        return None


def find_ge(frame, geometry: MinimapGeometry | None = None):
    """Locate the minimap and GE octagon together; ``(oct, geo)`` or None."""
    geo = geometry or locate_minimap(frame)
    if geo is None:
        return None
    oct_ = detect_ge_octagon(frame, geo)
    if oct_ is None:
        return None
    return oct_, geo


def minimap_walk_click(oct_: GeOctagon, geo: MinimapGeometry, *,
                       click_radius: float = CLICK_RADIUS,
                       stop_radius: float = STOP_RADIUS):
    """Frame coordinates to left-click on the minimap to walk toward
    the GE octagon centre, or None when already inside stop_radius.

    The click is clamped to ``click_radius`` from the minimap centre so
    it always lands on the walkable map interior (never on HUD orbs,
    border, or off-map UI)."""
    dx = float(oct_.cx) - float(geo.cx)
    dy = float(oct_.cy) - float(geo.cy)
    dist = float(np.hypot(dx, dy))
    if dist <= float(stop_radius):
        return None
    cr = min(float(click_radius), float(geo.radius) - 25.0)
    if cr <= 10.0:
        return None
    if dist > cr:
        f = cr / dist
        # Truncate the clamped vector components so integer rounding can
        # never push the click outside click_radius.
        x = int(geo.cx) + int(math.trunc(dx * f))
        y = int(geo.cy) + int(math.trunc(dy * f))
    else:
        x = int(round(float(geo.cx) + dx))
        y = int(round(float(geo.cy) + dy))
    return x, y


def octagon_distance(oct_: GeOctagon, geo: MinimapGeometry) -> float:
    return float(np.hypot(float(oct_.cx) - float(geo.cx),
                          float(oct_.cy) - float(geo.cy)))
