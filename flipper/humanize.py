"""Light humanized timing distributions for live input/scheduling.

The 2026-12-29 click-timing review found deterministic 45ms/char typing,
100ms/digit entry, 12ms backspace bursts, ~40ms fixed fast clicks and exact
state->click reactions.  This module centralizes right-skewed, bounded
timing so input code does not scatter new magic numbers.

2026-12-29 follow-up: the first humanization pass was far too slow in live
use (2x digit/name typing, ~5x backspace gaps, 200ms+ pre-click reaction,
1.12-2.3x settle waits, 3-13s poll jitter).  Defaults are now a light
profile: subtle +/-10% session tempo, near-original typing/click cadence
with small jitter, settle waits 0-10% above base, and rare ~40-120ms
micro-pauses.

Safety invariants:
* All delays are non-negative and finite; callers use existing interruptible
  sleeps (panic key still cancels every slice).
* Safety timeouts/poll gates are never shortened; humanization only adds
  reaction/settle time on top of existing waits (or replaces fixed input
  cadence with a bounded distribution spanning the old minimum upward).
* On failure/edge values the helpers return a conservative clamp, never raise.
"""
from __future__ import annotations

import math
import random
import threading

_MAX_REJECTS = 64


def _clamp(value: float, lo: float, hi: float) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return float(lo)
    if v != v:  # NaN
        return float(lo)
    if v < lo:
        return float(lo)
    if hi < v:
        return float(hi)
    return v


def truncated_lognormal(median: float, sigma: float = 0.35,
                        lo: float = 0.0, hi: float | None = None,
                        rng=None, scale: float = 1.0) -> float:
    """One bounded lognormal sample around ``median`` (right-skewed).

    Rejection-sampled into [lo, hi] with a clamped deterministic fallback so
    it can never loop forever. ``random`` module or a Random instance may be
    supplied as ``rng`` (tests inject a seeded Random).
    """
    try:
        med = float(median) * float(scale)
    except (TypeError, ValueError):
        med = 0.0
    lo_v = max(0.0, float(lo or 0.0))
    if hi is None:
        hi_v = med * 6.0 + lo_v + 1.0
    else:
        hi_v = max(lo_v, float(hi))
    if hi_v <= lo_v:
        return lo_v
    if med <= 0.0 or not math.isfinite(med):
        return _clamp(med, lo_v, hi_v)
    sig = abs(float(sigma or 0.0))
    if sig <= 1e-9:
        return _clamp(med, lo_v, hi_v)
    mu = math.log(med)
    source = rng if rng is not None else random
    gauss = getattr(source, "gauss", None)
    try:
        for _ in range(_MAX_REJECTS):
            x = math.exp(mu + sig * float(gauss(0.0, 1.0)))
            if lo_v <= x <= hi_v:
                return x
    except Exception:
        pass
    # Best-effort fallback: sample unconstrained once and clamp.
    try:
        x = math.exp(mu + sig * float(gauss(0.0, 1.0)))
    except Exception:
        x = med
    return _clamp(x, lo_v, hi_v)


def truncated_normal(mean: float, sigma: float = 2.0, lo: float = 0.0,
                     hi: float = 10.0, rng=None) -> float:
    """One bounded normal sample in ``[lo, hi]``.

    Rejection-sampled into the bounds with a clamped fallback after
    ``_MAX_REJECTS`` draws, so callers always get a finite value in range.
    ``random`` module or a Random instance may be supplied as ``rng``.
    """
    try:
        lo_v = max(0.0, float(lo or 0.0))
        hi_v = max(lo_v, float(hi))
    except (TypeError, ValueError):
        lo_v, hi_v = 0.0, 10.0
    try:
        mu = float(mean)
    except (TypeError, ValueError):
        mu = (lo_v + hi_v) / 2.0
    if not math.isfinite(mu):
        mu = (lo_v + hi_v) / 2.0
    mu = _clamp(mu, lo_v, hi_v)
    try:
        sig = abs(float(sigma or 0.0))
    except (TypeError, ValueError):
        sig = 0.0
    if not math.isfinite(sig):
        sig = 0.0
    if hi_v <= lo_v or sig <= 1e-9:
        return mu
    source = rng if rng is not None else random
    gauss = getattr(source, "gauss", None)
    try:
        for _ in range(_MAX_REJECTS):
            x = float(gauss(mu, sig))
            if lo_v <= x <= hi_v:
                return x
    except Exception:
        pass
    try:
        x = float(gauss(mu, sig))
    except Exception:
        x = mu
    return _clamp(x, lo_v, hi_v)


class TimingProfile:
    """Per-process humanized timing profile with a slow/fast session tempo."""

    def __init__(self, rng=None, tempo_sigma: float = 0.04,
                 micro_pause_prob: float = 0.002):
        self.rng = rng if rng is not None else random
        self._tempo_sigma = _clamp(tempo_sigma, 0.0, 0.5)
        self._micro_pause_prob = _clamp(micro_pause_prob, 0.0, 0.25)
        self._lock = threading.Lock()
        self._tempo = 1.0
        self.reseed_tempo()

    @property
    def tempo(self) -> float:
        with self._lock:
            return float(self._tempo)

    def reseed_tempo(self) -> float:
        if self._tempo_sigma <= 0.0:
            t = 1.0
        else:
            try:
                t = math.exp(self._tempo_sigma * float(self.rng.gauss(0.0, 1.0)))
            except Exception:
                t = 1.0
        t = _clamp(t, 0.90, 1.10)
        with self._lock:
            self._tempo = t
        return t

    def interval(self, median: float, sigma: float = 0.35,
                 lo: float | None = None, hi: float | None = None,
                 *, scale: bool = True) -> float:
        """Bounded lognormal interval (seconds); applies session tempo."""
        med = float(median) if median else 0.0
        lo_v = 0.0 if lo is None else max(0.0, float(lo))
        hi_v = None if hi is None else float(hi)
        if med <= 0.0:
            return lo_v
        if hi_v is not None and hi_v < lo_v:
            hi_v = lo_v
        return truncated_lognormal(
            med, sigma=sigma, lo=lo_v, hi=hi_v, rng=self.rng,
            scale=self.tempo if scale else 1.0)

    def reaction(self, median: float = 0.22) -> float:
        """Human visual reaction/hesitation before an action (clamped)."""
        return self.interval(median, sigma=0.35,
                             lo=median * 0.55, hi=median * 2.0)

    def micro_pause(self, prob: float = 0.0,
                    lo: float = 0.04, hi: float = 0.12) -> float:
        """Occasional longer pause at natural boundaries (0 when not drawn)."""
        p = _clamp(self._micro_pause_prob + float(prob or 0.0), 0.0, 1.0)
        if p <= 0.0:
            return 0.0
        try:
            draw = float(self.rng.random())
        except Exception:
            return 0.0
        if draw >= p:
            return 0.0
        mid = (float(lo) + float(hi)) / 2.0
        return self.interval(mid, sigma=0.3, lo=lo, hi=hi, scale=False)

    def settle(self, base: float, *, sigma: float = 0.28,
               max_factor: float = 2.2) -> float:
        """Randomized settle >= base (never shorter than the old constant)."""
        b = max(0.0, float(base or 0.0))
        if b <= 0.0:
            return 0.0
        return self.interval(b * 1.02, sigma=sigma, lo=b,
                             hi=b * max(1.0, float(max_factor)))


def humanized_enabled(obj) -> bool:
    """True when *obj* carries an active humanized input controller."""
    try:
        inp = getattr(obj, "input", obj)
        if not getattr(inp, "_humanize", False):
            return False
        cfg = getattr(obj, "cfg", None)
        if cfg is not None and not bool(getattr(cfg, "humanize_enabled", True)):
            return False
        return True
    except Exception:
        return False
