"""Template + color matching with confidence scores and debug overlays."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np


@dataclass
class Match:
    name: str
    score: float
    x: int  # top-left in frame coords
    y: int
    w: int
    h: int

    @property
    def center(self) -> tuple[int, int]:
        return (self.x + self.w // 2, self.y + self.h // 2)


class Vision:
    def __init__(self, templates_dir: str | Path, threshold: float = 0.85):
        self.dir = Path(templates_dir)
        self.threshold = threshold
        self.templates: dict[str, np.ndarray] = {}
        if self.dir.exists():
            for p in sorted(self.dir.glob("*.png")):
                img = cv2.imread(str(p))
                if img is not None:
                    self.templates[p.stem] = img

    def find(self, frame: np.ndarray, name: str,
             threshold: float | None = None,
             roi: tuple[int, int, int, int] | None = None) -> Match | None:
        """Template match, optionally restricted to ``roi=(x1,y1,x2,y2)``
        (clamped to frame bounds, ints). Returned ``Match.x/y`` stay in
        full-frame coordinates (ROI offset added back), so ``center`` is
        unchanged versus a full-frame search. ``roi=None`` (default)
        keeps the original full-frame behaviour for every caller."""
        tpl = self.templates.get(name)
        if tpl is None or tpl.shape[0] > frame.shape[0] or tpl.shape[1] > frame.shape[1]:
            return None
        ox = oy = 0
        view = frame
        if roi is not None:
            x1, y1, x2, y2 = (int(v) for v in roi)
            x1 = max(0, min(x1, frame.shape[1]))
            y1 = max(0, min(y1, frame.shape[0]))
            x2 = max(0, min(x2, frame.shape[1]))
            y2 = max(0, min(y2, frame.shape[0]))
            if x2 - x1 < tpl.shape[1] or y2 - y1 < tpl.shape[0]:
                return None
            view = frame[y1:y2, x1:x2]
            ox, oy = x1, y1
        res = cv2.matchTemplate(view, tpl, cv2.TM_CCOEFF_NORMED)
        _, maxv, _, maxloc = cv2.minMaxLoc(res)
        thr = self.threshold if threshold is None else threshold
        if maxv < thr:
            return None
        return Match(name, float(maxv), maxloc[0] + ox, maxloc[1] + oy,
                     tpl.shape[1], tpl.shape[0])

    def find_all(self, frame: np.ndarray,
                 roi_map: dict[str, tuple[int, int, int, int]] | None = None
                 ) -> dict[str, Match]:
        out = {}
        for name in self.templates:
            roi = roi_map.get(name) if roi_map else None
            m = self.find(frame, name, roi=roi)
            if m:
                out[name] = m
        return out

    def find_color_blob(self, frame: np.ndarray, bgr: tuple[int, int, int],
                        tolerance: int = 15,
                        roi: tuple[int, int, int, int] | None = None) -> tuple[int, int] | None:
        """Simba-style: centroid of pixels within tolerance of a BGR color. ROI=(x,y,w,h)."""
        img = frame
        ox = oy = 0
        if roi:
            x, y, w, h = roi
            img = frame[y:y + h, x:x + w]
            ox, oy = x, y
        lo = np.array([max(0, c - tolerance) for c in bgr], dtype=np.uint8)
        hi = np.array([min(255, c + tolerance) for c in bgr], dtype=np.uint8)
        mask = cv2.inRange(img, lo, hi)
        ys, xs = np.nonzero(mask)
        if len(xs) == 0:
            return None
        return (int(xs.mean()) + ox, int(ys.mean()) + oy)

    @staticmethod
    def annotate(frame: np.ndarray, matches: dict[str, Match]) -> np.ndarray:
        out = frame.copy()
        for m in matches.values():
            cv2.rectangle(out, (m.x, m.y), (m.x + m.w, m.y + m.h), (0, 255, 0), 2)
            cv2.putText(out, f"{m.name} {m.score:.2f}", (m.x, max(0, m.y - 4)),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 0), 1, cv2.LINE_AA)
        return out
