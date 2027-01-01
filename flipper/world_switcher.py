"""World-switcher page reader and row-click geometry.

The login-screen "Select a world" list is sorted by world number in two
columns of 21 rows (42 worlds per page).  Row numbers are rendered in a
fixed game font; this module reads them with a tiny template matcher so
the bot can find its configured default world regardless of which page
currently holds it (and fail closed if the page cannot be read).

Pure functions only: the caller (GEClient.relogin) owns all clicking
and state transitions.
"""
from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np

# Layout calibrated on the 1435x949 live frame.  Anchor everything to the
# matched world_confirm button centre so the x-offset also works on the
# 1407x934 client-content frames (which are shifted -14 px in x).
WORLD_ROWS_PER_COLUMN = 21
WORLD_ROW_PITCH = 33.2
ROW0_Y_FROM_CONFIRM = 81.0
LEFT_DIGIT_X_FROM_CONFIRM = -1280   # appends relative to confirm centre x
RIGHT_DIGIT_X_FROM_CONFIRM = -797
DIGIT_BOX_WIDTH = 46
LEFT_ROW_X_FROM_CONFIRM = -1071     # row click centre (left column)
RIGHT_ROW_X_FROM_CONFIRM = -588     # row click centre (right column)

# Glyph classification gates: exact game font, templates harvested from
# the live switcher frame.  Fail closed when ambiguous.
GLYPH_MAX_DIST = 0.30
GLYPH_MIN_MARGIN = 0.01

# Background-aware dark-pixel cutoff.  Normal rows have a mid-grey pill;
# the current/selected world row is much brighter, and the PvP world row
# is dark red with black digits.  A fixed cutoff merged the whole red row
# into the mask or clipped antialiased strokes on the bright row.  Estimate
# the pill background per cell from its upper brightness percentile and
# threshold a fraction below it.
GLYPH_BG_PERCENTILE = 70.0
GLYPH_BG_FACTOR = 0.55
GLYPH_MIN_THRESH = 45
GLYPH_MAX_THRESH = 95


def _load_digit_templates(templates_dir) -> dict[str, list[np.ndarray]]:
    base = Path(templates_dir) / "world_digits"
    out: dict[str, list[np.ndarray]] = {}
    if not base.is_dir():
        return out
    for p in sorted(base.glob("*.png")):
        try:
            digit = str(int(p.stem.split("_")[0]))
        except (ValueError, IndexError):
            continue
        img = cv2.imread(str(p), cv2.IMREAD_GRAYSCALE)
        if img is None:
            continue
        out.setdefault(digit, []).append(img)
    return out


def _segment_glyphs(reg: np.ndarray) -> list[np.ndarray] | None:
    """Split a 3-digit number mask into exactly three normalized glyphs.

    ``reg`` is the binary dark-pixel mask for the digits cell.  Returns
    None unless exactly three glyphs can be isolated.
    """
    colcount = reg.sum(axis=0)
    cols = colcount >= 2
    runs: list[list[int]] = []
    start = None
    for i, on in enumerate(cols):
        if on and start is None:
            start = i
        elif not on and start is not None:
            if i - start >= 3:
                runs.append([start, i])
            start = None
    if start is not None and len(cols) - start >= 3:
        runs.append([start, len(cols)])
    # A pair of "1" digits can share a sub-pixel bridge: split any wide
    # run at its minimum-interior column.
    fixed: list[list[int]] = []
    for a, b in runs:
        w = b - a
        if w >= 19:
            n = max(2, int(round(w / 12.0)))
            cuts = [a]
            for k in range(1, n):
                est = a + int(round(w * k / n))
                lo = max(a + 3, est - 4)
                hi = min(b - 3, est + 5)
                cut = (lo + int(np.argmin(colcount[lo:hi]))
                       if hi > lo else est)
                cuts.append(cut)
            cuts.append(b)
            for i in range(len(cuts) - 1):
                fixed.append([cuts[i], cuts[i + 1]])
        else:
            fixed.append([a, b])
    if len(fixed) != 3:
        return None
    glyphs: list[np.ndarray] = []
    for a, b in fixed:
        sub = reg[:, a:b]
        ys, xs = np.where(sub > 0)
        if len(xs) == 0:
            return None
        y0, y1 = ys.min(), ys.max() + 1
        crop = sub[y0:y1, xs.min():xs.max() + 1]
        mask = (crop > 0).astype(np.uint8) * 255
        glyphs.append(cv2.resize(mask, (16, 20),
                                 interpolation=cv2.INTER_NEAREST))
    return glyphs


def _classify_glyph(glyph: np.ndarray,
                    templates: dict[str, list[np.ndarray]]):
    """Return (digit, dist, margin) or None if ambiguous/unmatched."""
    if not templates:
        return None
    scores: dict[str, float] = {}
    g = glyph.astype(np.int16)
    for digit, tpls in templates.items():
        best = 1.0
        for t in tpls:
            if t.shape != glyph.shape:
                continue
            d = float((np.abs(g - t.astype(np.int16)) > 127).mean())
            if d < best:
                best = d
        scores[digit] = best
    ranked = sorted(scores.items(), key=lambda kv: kv[1])
    if len(ranked) < 2:
        return None
    best_d, best_dist = ranked[0]
    second = ranked[1][1]
    margin = second - best_dist
    if best_dist > GLYPH_MAX_DIST or margin < GLYPH_MIN_MARGIN:
        return None
    return best_d, best_dist, margin


def _dark_glyph_mask(cell_gray: np.ndarray) -> np.ndarray:
    """Binarise a digit cell relative to its own pill background."""
    bg = float(np.percentile(cell_gray, GLYPH_BG_PERCENTILE))
    thr = int(np.clip(bg * GLYPH_BG_FACTOR,
                      GLYPH_MIN_THRESH, GLYPH_MAX_THRESH))
    return (cell_gray < thr).astype(np.uint8)


def read_number_cell(frame: np.ndarray, x1: int, cy: int,
                     templates: dict[str, list[np.ndarray]]) -> int | None:
    """Read the 3-digit world number in one row cell, else None."""
    if frame is None or getattr(frame, "ndim", 0) != 3:
        return None
    h, w = frame.shape[:2]
    if x1 < 0 or x1 + DIGIT_BOX_WIDTH > w or cy - 10 < 0 or cy + 11 > h:
        return None
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    reg = _dark_glyph_mask(gray[cy - 10:cy + 11, x1:x1 + DIGIT_BOX_WIDTH])
    glyphs = _segment_glyphs(reg)
    if glyphs is None:
        return None
    digits = []
    for g in glyphs:
        c = _classify_glyph(g, templates)
        if c is None:
            return None
        digits.append(c[0])
    try:
        return int("".join(digits))
    except ValueError:
        return None


def read_world_rows(frame: np.ndarray, confirm_center,
                    templates_dir) -> dict[tuple[int, int], int]:
    """Read all readable (column, row) -> world number entries on a page.

    Column 0 = left, 1 = right; row 0..20 top to bottom.  Unreadable
    cells are omitted (callers must treat missing entries as unknown,
    never as a wrong world).
    """
    out: dict[tuple[int, int], int] = {}
    if frame is None or confirm_center is None:
        return out
    templates = _load_digit_templates(templates_dir)
    if not templates:
        return out
    cx = float(confirm_center[0])
    cy = float(confirm_center[1])
    for col, dx in ((0, LEFT_DIGIT_X_FROM_CONFIRM),
                    (1, RIGHT_DIGIT_X_FROM_CONFIRM)):
        x1 = int(round(cx + dx))
        for row in range(WORLD_ROWS_PER_COLUMN):
            y = int(round(cy + ROW0_Y_FROM_CONFIRM
                          + row * WORLD_ROW_PITCH))
            num = read_number_cell(frame, x1, y, templates)
            if num is not None:
                out[(col, row)] = num
    return out


def find_world(rows: dict[tuple[int, int], int], target: int):
    """Return (column, row, world) for target, else None."""
    for (col, row), world in sorted(rows.items()):
        if world == target:
            return col, row, world
    return None


def row_click_point(confirm_center, col: int, row: int) -> tuple[int, int]:
    """Frame coordinates of a click inside the given world row."""
    cx, cy = float(confirm_center[0]), float(confirm_center[1])
    dx = LEFT_ROW_X_FROM_CONFIRM if col == 0 else RIGHT_ROW_X_FROM_CONFIRM
    x = int(round(cx + dx))
    y = int(round(cy + ROW0_Y_FROM_CONFIRM + row * WORLD_ROW_PITCH))
    return x, y
