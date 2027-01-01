"""Live, redrawing terminal dashboard for the flipper console.

The dashboard redraws a single frame in place (home/clear + full
frame on every refresh) so the console never accumulates scrolling
history.  The historical record is unchanged: the rotating file log
under ``flipper/debug/logs/flipper-run-*.log`` still receives every
line exactly as before (see :mod:`flipper.runtime`); this module only
changes what the *console* shows.

The actual console output remains display-only; the only interactive
part is the ``[P PAUSE]`` / ``[P RESUME]`` footer button (plus the
``P`` key) handled by :mod:`flipper.console_pause`, which toggles the
existing operator pause marker file and never touches trading state.

Stdlib only.  Rendering is pure string building (``render()``) so it
is unit-testable without a tty, threads, or hard-coding a terminal
size, and drawing failures are suppressed at the write boundary so
the dashboard can never crash the trading loop.
"""
from __future__ import annotations

import logging
import math
import os
import re
import shutil
import sys
import textwrap
import threading
import time
from collections import deque

from .modes import (MODE_ACTIVE, MODE_AFK, MODE_CONSOLE_DOCS, MODE_LABELS,
                    MODE_SLEEP, normalize_mode)

__all__ = ["Dashboard", "DashboardLogHandler"]

_HOME_CLEAR = "\x1b[H\x1b[J"
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_BOARD_HEADER_RE = re.compile(r"^\[\d\d:\d\d:\d\d\] coins=")
_RAW_SLOT_RE = re.compile(r"^\s*slot [0-2]:\s")

# ANSI SGR codes (bold / dim / standard + bright foregrounds).
_BOLD = "1"
_DIM = "2"
_RED = "31"
_GREEN = "32"
_YELLOW = "33"
_BLUE = "34"
_MAGENTA = "35"
_CYAN = "36"
_BRIGHT_GREEN = "92"
_BRIGHT_MAGENTA = "95"
_BRIGHT_CYAN = "96"

_HORIZON_TAGS = {
    "patient": "PATIENT BUY",
    "patient_sell": "PATIENT SELL",
    "afk": "AFK",
    "probe": "PROBE",
    "leftover": "CLEANUP",
    "cleanup": "CLEANUP",
}

_STATE_CODES = {
    "EMPTY": _DIM,
    "BUYING": _YELLOW,
    "SELLING": _CYAN,
    "BOUGHT": _GREEN,
    "SOLD": _GREEN,
}


def _enable_vt_processing() -> None:
    """Best-effort ENABLE_VIRTUAL_TERMINAL_PROCESSING on Windows.

    Any failure (redirected handle, old console) is ignored: the
    dashboard simply prints plain text with escape sequences that a
    legacy console may show literally, which is still readable.
    """
    if os.name != "nt":
        return
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_ulong(0)
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except Exception:
        pass


def _clean_text(text, limit: int | None = None) -> str:
    """Strip ANSI escapes/control chars, collapse tabs, truncate."""
    s = _ANSI_RE.sub("", str(text if text is not None else ""))
    s = _CTRL_RE.sub("", s)
    s = " ".join(s.replace("\t", " ").splitlines())
    s = s.strip()
    if limit is not None and len(s) > limit:
        s = s[: max(0, limit - 1)] + "…"
    return s


def _trunc(s: str, width: int) -> str:
    s = str(s)
    if width <= 0:
        return ""
    if len(s) <= width:
        return s
    if width == 1:
        return "…"
    return s[: width - 1] + "…"


def _f(v, default: float = 0.0) -> float:
    try:
        if v is None or isinstance(v, bool):
            return default
        return float(v)
    except (TypeError, ValueError, OverflowError):
        return default


def _i(v, default: int = 0) -> int:
    try:
        if v is None or isinstance(v, bool):
            return default
        return int(float(v))
    except (TypeError, ValueError, OverflowError):
        return default


def _fmt_gp(v) -> str:
    if v is None:
        return "—"
    try:
        return f"{float(v):,.0f}"
    except (TypeError, ValueError):
        return "—"


def _fmt_signed(v) -> str:
    try:
        return f"{float(v):+,.0f}"
    except (TypeError, ValueError):
        return "—"


def _fmt_uptime(seconds: float) -> str:
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hh, rem = divmod(rem, 3600)
    mm, ss = divmod(rem, 60)
    if days:
        return f"{days:02d}:{hh:02d}:{mm:02d}:{ss:02d}"
    return f"{hh:02d}:{mm:02d}:{ss:02d}"


def _fmt_countdown(seconds: float) -> str:
    """Compact countdown: MM:SS under an hour, H:MM:SS otherwise."""
    total = max(0, int(seconds))
    hh, rem = divmod(total, 3600)
    mm, ss = divmod(rem, 60)
    if hh:
        return f"{hh}:{mm:02d}:{ss:02d}"
    return f"{mm:02d}:{ss:02d}"


def _fmt_since(ts, now_f) -> str:
    """Short local clock label: HH:MM today, else DD Mon HH:MM."""
    try:
        t = time.localtime(float(ts))
        n = time.localtime(float(now_f))
        if t.tm_year == n.tm_year and t.tm_yday == n.tm_yday:
            return time.strftime("%H:%M", t)
        return time.strftime("%d %b %H:%M", t)
    except (TypeError, ValueError, OverflowError, OSError):
        return "?"


def _pct_text(pct: float) -> str:
    pct = max(0.0, min(100.0, float(pct)))
    if 0 < pct < 1:
        return "<1%"
    if 99 < pct < 100:
        return ">99%"
    return f"{pct:.0f}%"


def _period_phrase(snap, prefix, hours):
    value = snap.get("pnl_" + prefix)
    if value is None:
        return None
    txt = _fmt_signed(value) + " gp"
    try:
        if hours and float(hours) > 0:
            txt += f" ({_fmt_signed(_f(value) / float(hours))} gp/h)"
    except (TypeError, ValueError, ZeroDivisionError):
        pass
    wins, losses = snap.get("wins_" + prefix), snap.get("losses_" + prefix)
    if wins is not None or losses is not None:
        w, l = _i(wins), _i(losses)
        txt += (f" with {w} win" + ("" if w == 1 else "s")
                + f", {l} loss" + ("" if l == 1 else "es"))
    return txt


def _session_summary(snap, now_f, display_status, by_slot, states, run_hours):
    """Plain-English summary of the session for the SUMMARY box."""
    parts = []
    breaker = _clean_text(snap.get("breaker_reason") or "")
    pin_bad = snap.get("pin_ok") is False
    if display_status == "HALTED":
        if breaker:
            parts.append("Trading is HALTED by the breaker; "
                         "no new buys until reviewed.")
        elif pin_bad:
            parts.append("Trading is HALTED by a PIN issue; "
                         "no new buys until reviewed.")
        else:
            parts.append("Trading is HALTED by a safety guard; "
                         "no new buys until reviewed.")
    elif display_status == "PANIC":
        parts.append("PANIC halt is active; trading is stopped.")
    elif display_status == "PAUSED":
        parts.append("Paused at a safe boundary; offers are untouched.")
    elif display_status == "PAUSING":
        parts.append("Pause requested; waiting for the next safe boundary.")
    elif display_status == "READ-ONLY":
        parts.append("Live input is halted; read-only monitoring only.")
    elif display_status == "STARTING":
        parts.append("Starting up; waiting for the first cycle.")
    elif breaker:
        parts.append("Running with a breaker warning.")
    elif pin_bad:
        parts.append("Running with a PIN issue.")
    else:
        parts.append("Running normally.")

    sess_ts = snap.get("session_start_ts")
    sess_hours = (max(0.0, now_f - _f(sess_ts, now_f)) / 3600.0
                  if sess_ts is not None else 0.0)
    sess = _period_phrase(snap, "session", sess_hours)
    run = _period_phrase(snap, "run", run_hours)
    run_differs = (
        snap.get("pnl_run") != snap.get("pnl_session")
        or _i(snap.get("wins_run")) != _i(snap.get("wins_session"))
        or _i(snap.get("losses_run")) != _i(snap.get("losses_session"))
    )
    if sess:
        if run and run_differs:
            parts.append(f"Session is {sess}; this run is {run}.")
        else:
            parts.append(f"Session is {sess}.")
    elif run:
        parts.append(f"This run is {run}.")

    active = []
    counts = {}
    empty = 0
    for s_no in (0, 1, 2):
        st = states[s_no] if s_no < len(states) else "—"
        if st in ("EMPTY", "—", ""):
            empty += 1
            continue
        entry = by_slot.get(s_no) or {}
        item = entry.get("item") or entry.get("itemName") \
            or entry.get("name") or f"item {entry.get('item_id', '?')}"
        item = _clean_text(item)
        try:
            done = entry.get("done")
            total = _i(entry.get("total"))
            pct = (100.0 * max(0, _i(done)) / total
                   if done is not None and total > 0 else None)
        except (TypeError, ValueError):
            pct = None
        active.append((st, item, pct))
        counts[st.lower()] = counts.get(st.lower(), 0) + 1
    if not active:
        parts.append("All 3 GE slots are empty; no offers are resting.")
        return " ".join(parts)
    breakdown = ", ".join(f"{n} {name}" for name, n in counts.items())
    if len(active) == 3:
        slot_txt = f"All 3 GE slots are busy ({breakdown})"
    else:
        verb = "is" if len(active) == 1 else "are"
        slot_txt = (f"{len(active)} of 3 GE slots {verb} busy ({breakdown}); "
                    f"{empty} empty")
    with_pct = [(pct, item) for _st, item, pct in active if pct is not None]
    if not with_pct:
        slots_tail = "offer progress is not available yet"
    else:
        leader_pct, leader_item = max(with_pct, key=lambda pair: pair[0])
        if leader_pct >= 100:
            slots_tail = f"{leader_item} is fully filled"
        elif leader_pct > 0:
            slots_tail = (f"{leader_item} is furthest along at "
                          f"{_pct_text(leader_pct)}")
        else:
            slots_tail = "none of the offers have filled yet"
        others = len(active) - 1
        if others > 0 and 0 < leader_pct < 100:
            slots_tail += ("; the other offer is still open" if others == 1
                           else f"; the other {others} offers are still open")
    parts.append(slot_txt + "; " + slots_tail + ".")
    return " ".join(parts)


def _session_summary_compact(snap, now_f, display_status, by_slot, states,
                             run_hours, max_len=None):
    """One-line summary for short consoles / when the feed needs the space."""
    breaker = _clean_text(snap.get("breaker_reason") or "")
    pin_bad = snap.get("pin_ok") is False
    if display_status == "HALTED":
        status = ("Halted by breaker" if breaker else
                  "Halted by PIN issue" if pin_bad else "Halted by safety guard")
    elif display_status == "PANIC":
        status = "PANIC halt"
    elif display_status == "PAUSED":
        status = "Paused safely"
    elif display_status == "PAUSING":
        status = "Pausing safely"
    elif display_status == "READ-ONLY":
        status = "Read-only monitoring"
    elif display_status == "STARTING":
        status = "Starting up"
    elif breaker:
        status = "Running with breaker warning"
    elif pin_bad:
        status = "Running with PIN issue"
    else:
        status = "Running normally"

    prefix = "session"
    value = snap.get("pnl_session")
    sess_ts = snap.get("session_start_ts")
    hours = (max(0.0, now_f - _f(sess_ts, now_f)) / 3600.0
             if sess_ts is not None else 0.0)
    if value is None:
        prefix, value, hours = "run", snap.get("pnl_run"), run_hours
    bits = [status]
    if value is not None:
        label = "Session" if prefix == "session" else "Run"
        pnl = f"{label} {_fmt_signed(value)} gp"
        try:
            if hours and float(hours) > 0:
                pnl += f" ({_fmt_signed(_f(value) / float(hours))} gp/h)"
        except (TypeError, ValueError, ZeroDivisionError):
            pass
        wins, losses = snap.get("wins_" + prefix), snap.get("losses_" + prefix)
        if wins is not None or losses is not None:
            pnl += f" {_i(wins)}W/{_i(losses)}L"
        bits.append(pnl)

    active = 0
    leader = None
    for s_no in (0, 1, 2):
        st = states[s_no] if s_no < len(states) else "—"
        if st in ("EMPTY", "—", ""):
            continue
        active += 1
        entry = by_slot.get(s_no) or {}
        try:
            done = entry.get("done")
            total = _i(entry.get("total"))
            if done is not None and total > 0:
                pct = 100.0 * max(0, _i(done)) / total
                if leader is None or pct > leader[0]:
                    item = _clean_text(
                        entry.get("item") or entry.get("itemName")
                        or entry.get("name") or f"item {entry.get('item_id', '?')}")
                    leader = (pct, item)
        except (TypeError, ValueError):
            pass
    bits.append(f"{active}/3 slots busy")
    core = "; ".join(bits)
    if leader and 0 < leader[0] < 100:
        extra = f" ({leader[1]} {_pct_text(leader[0])})"
        if max_len is None or len(core) + len(extra) + 1 <= max_len:
            core += extra
    return core + "."


def _signed_code(value: float) -> str:
    if value > 0:
        return _GREEN
    if value < 0:
        return _RED
    return _DIM


_FLOOR = re.compile(
    r"STALL slot (\d+): early off-market sell (.+?) @([\d,]+) "
    r"\(5m avg_high ([\d,]+)\) flat ([\d.]+m) - no safe step "
    r"\(step to ([\d,]+) would not clear held margin floor over cost ([\d,]+)\)")
_HOLD = re.compile(r"STALL slot (\d+): (.+?) flat ([\d.]+min) but thesis still valid - holding price")
_RETURN = re.compile(
    r"STALL slot (\d+): cancelled invalid sell (.+?) \(verified EMPTY/collected; "
    r"([\d,]+)x \2 returned to inventory as held lot at basis ([\d,]+) "
    r"\(not sold at a loss\); no re-quote: step to ([\d,]+) would not clear held margin floor over cost \4\)")
_RELIST = re.compile(
    r"held (\d[\d,]{0,18})x (.+?): (?:full-stack )?relisted @([\d,]+) on rebound "
    r"\(cost basis ([\d,]+), Bridge-verified\)")
_FLOOR_ASK = re.compile(
    r"held (\d[\d,]{0,18})x (.+?): no-loss floor ask @([\d,]+) listed "
    r"\(cost basis ([\d,]+), Bridge-verified\)")
_REQUOTE = re.compile(
    r"STALL slot (\d+): cancelled and re-quoted FULL-STACK sell "
    r"([\d,]+)x (.+?) @([\d,]+) \(no pencil\)")


def _event(text, level):
    """Return label, colour, detail and optional repeat key. Fail open to raw text."""
    action = text.startswith("->")
    body = text.removeprefix("->").lstrip()
    low = body.lower()
    if level in ("ERROR", "CRITICAL") or re.search(
            r"\b(panic|error|failed|exception|breaker|halt(?:ed)?|not (?:bridge-)?verified)\b", low):
        return "ERROR", _RED, body, None
    # Real supervisor action lines use " - because: " (hyphen) while
    # older/display fixtures use an em dash; normalize before splitting
    # so compact detail formatting (HOLD/RELIST/EMPTY/...) works live.
    body = body.replace(" - because: ", " — because: ")
    main, _, reason = body.partition(" — because: ")
    if match := _REQUOTE.fullmatch(main):
        slot, qty, item, price = match.groups()
        detail = f"S{slot}  {item} · {qty}x @{price} · full-stack requote"
        if old := re.search(r"stepped sell ([\d,]+)->([\d,]+)", reason):
            detail = f"S{slot}  {item} · @{old[1]} -> @{old[2]} · {qty}x full-stack"
        return "STALL", _YELLOW, detail, ("requote", slot, price, qty)
    if match := _FLOOR.fullmatch(main):
        slot, item, price, avg, flat, step, cost = match.groups()
        detail = (f"S{slot}  {item} @{price} · floor blocks {step} · flat {flat}"
                  f" · cost {cost} · 5m avg high {avg}")
        return "STALL", _YELLOW, detail, (slot, level, main.replace(f"flat {flat}", "flat"), reason)
    if match := _HOLD.fullmatch(main):
        slot, item, flat = match.groups()
        return ("HOLD", _YELLOW, f"S{slot}  {item} · flat {flat} · thesis valid, price unchanged",
                (slot, level, main.replace(f"flat {flat}", "flat"), reason))
    if match := _RETURN.fullmatch(main):
        slot, item, qty, basis, step = match.groups()
        return ("CANCEL", _YELLOW, f"S{slot}  {item} · {qty} returned to inventory · basis {basis} · floor blocks {step}", None)
    if match := _RELIST.fullmatch(main):
        qty, item, price, basis = match.groups()
        detail = f"{int(qty.replace(',', '')):,}x {item} @{price} · basis {basis} · Bridge verified"
        if gain := re.search(r"([+-][\d,]+/u) \(est ([+-][\d,]+) total\)", reason):
            detail += f" · {gain[1]} (est {gain[2]})"
        return "RELIST", _YELLOW if level in ("WARN", "WARNING") else _GREEN, detail, None
    if match := _FLOOR_ASK.fullmatch(main):
        qty, item, price, basis = match.groups()
        detail = (f"{int(qty.replace(',', '')):,}x {item} @{price} · "
                  f"basis {basis} · no-loss floor ask · Bridge verified")
        if gain := re.search(r"([+-][\d,]+/u) \(est ([+-][\d,]+) total\)", reason):
            detail += f" · {gain[1]} (est {gain[2]})"
        return "RELIST", _YELLOW if level in ("WARN", "WARNING") else _GREEN, detail, None
    if match := re.fullmatch(
            r"slot (\d+) still EMPTY - no eligible patient/cleanup candidate",
            main):
        slot = match.group(1)
        why = _trunc(reason, 72) if reason else "no eligible candidate"
        return "EMPTY", _YELLOW, f"S{slot}  empty · {why}", ("empty", slot, why)
    if level in ("WARNING", "WARN") or re.search(r"stall|warn|refus|skipp|blocked|no candidate", low):
        return "WARN", _YELLOW, body, None
    if "patient" in low:
        return "PATIENT", _BRIGHT_MAGENTA, body, None
    if "probe" in low:
        return "PROBE", _BRIGHT_CYAN, body, None
    return ("▸", _GREEN, body, None) if action else ("•", _DIM, body, None)


class _StdoutProxy:
    """Line-buffering ``sys.stdout`` replacement.

    Complete non-empty lines are forwarded to the dashboard trace
    (shown in the NOW footer) instead of scrolling the console.
    The dashboard itself never writes through this proxy -- it
    writes to the saved original stream -- so there is no recursion.
    """

    encoding = "utf-8"
    errors = "replace"

    def __init__(self, dashboard: "Dashboard", original):
        self._dashboard = dashboard
        self._original = original
        self.encoding = getattr(original, "encoding", None) or "utf-8"
        self.errors = getattr(original, "errors", None) or "replace"
        self._buffer = ""

    def write(self, text):
        if text is None:
            return 0
        s = str(text)
        self._buffer += s
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            line = line.rstrip("\r")
            if line.strip():
                try:
                    self._dashboard.set_trace(line)
                except Exception:
                    pass
        return len(s)

    def flush(self):
        # Incomplete lines stay buffered until their newline arrives.
        try:
            orig_flush = getattr(self._original, "flush", None)
            if callable(orig_flush):
                orig_flush()
        except Exception:
            pass

    def isatty(self):
        return True

    def fileno(self):
        fn = getattr(self._original, "fileno", None)
        if callable(fn):
            return fn()
        raise OSError("original stream has no fileno")

    def __getattr__(self, name):
        return getattr(self._original, name)


class Dashboard:
    """Redrawing console frame with periodic + on-demand refresh.

    Constructor seams (all optional): ``stream`` is the real output
    target (defaults to the current ``sys.stdout`` at construction,
    captured in :meth:`start` when stdout is redirected);
    ``start_ts`` anchors uptime/hourly math; ``refresh_s=0`` disables
    the background thread (manual :meth:`render_once` / synchronous
    redraws on update instead); ``color=False`` (or a ``NO_COLOR``
    env var) yields plain text; ``enabled=False`` makes every method
    a safe no-op.  No thread is started and ``sys.stdout`` is not
    touched until :meth:`start` is called.
    """

    def __init__(self, stream=None, run_id=None, start_ts=None,
                 refresh_s=1.0, color=True, redirect_stdout=False,
                 enabled=True, paused_fn=None, sleep_state_fn=None,
                 mode_request_fn=None):
        self.stream = stream
        self._stream = stream
        self._original_stream = stream
        self.run_id = run_id
        self._paused_fn = paused_fn
        self._sleep_state_fn = sleep_state_fn
        self._mode_request_fn = mode_request_fn
        self.start_ts = _f(start_ts, 0.0) if start_ts is not None else None
        try:
            self.refresh_s = float(refresh_s)
        except (TypeError, ValueError):
            self.refresh_s = 1.0
        self.redirect_stdout = bool(redirect_stdout)
        self.enabled = bool(enabled)
        # Effective colour: explicit flag, NO_COLOR env, enabled gate.
        self._color_on = bool(enabled) and bool(color) \
            and "NO_COLOR" not in os.environ
        self._lock = threading.RLock()
        self._snapshot: dict = {}
        self.snapshot = self._snapshot
        self.activity: deque = deque(maxlen=10)
        self._activity = self.activity
        # Keep the public raw window intact; repeated checks consume just
        # one place in the separate, equally bounded display history.
        self._events = deque(maxlen=10)
        self._trace = ""
        self.trace = ""
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._started = False
        self._closed = False
        self._proxy: _StdoutProxy | None = None
        self._saved_stdout = None
        # (row, col_start, col_end) of the clickable pause/resume and
        # sleep/wake buttons in the last rendered frame, in console cell
        # coordinates.
        self._button_rect = None
        self._sleep_button_rect = None
        self._mode_button_rects = {}
        if self._color_on:
            _enable_vt_processing()

    # -- lifecycle ------------------------------------------------------
    def start(self):
        """Anchor start_ts, optionally hijack stdout, spawn refresh."""
        if not self.enabled or self._closed or self._started:
            return self
        with self._lock:
            if self._started or self._closed:
                return self
            self._started = True
            if self.start_ts is None:
                self.start_ts = time.time()
            if self._color_on:
                _enable_vt_processing()
            if self._original_stream is None:
                self._original_stream = sys.stdout
                self._stream = self._original_stream
                self.stream = self._original_stream
            if self.redirect_stdout:
                try:
                    self._saved_stdout = sys.stdout
                    self._proxy = _StdoutProxy(self, self._saved_stdout)
                    sys.stdout = self._proxy
                except Exception:
                    self._proxy = None
                    self._saved_stdout = None
            if self.refresh_s and self.refresh_s > 0:
                self._thread = threading.Thread(
                    target=self._refresh_loop,
                    name="flipper-dashboard",
                    daemon=True,
                )
                self._thread.start()
        return self

    def close(self):
        """Stop the refresh thread and restore stdout (idempotent)."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            was_started = self._started
            self._started = False
            thread = self._thread
            self._thread = None
            proxy = self._proxy
            saved = self._saved_stdout
            self._proxy = None
            self._saved_stdout = None
            original = self._original_stream
        try:
            self._stop.set()
            self._wake.set()
        except Exception:
            pass
        if thread is not None:
            try:
                thread.join(timeout=1.0)
            except Exception:
                pass
        if proxy is not None:
            try:
                if sys.stdout is proxy:
                    sys.stdout = saved if saved is not None else original
            except Exception:
                pass
        if was_started and original is not None:
            try:
                original.write("\n")
                flush = getattr(original, "flush", None)
                if callable(flush):
                    flush()
            except Exception:
                pass

    # -- state updates --------------------------------------------------
    def request_redraw(self):
        """Wake the refresh thread for an immediate redraw (best-effort)."""
        self._request_redraw()

    def get_button_rect(self):
        """Return ``(row, col_start, col_end)`` of the pause button."""
        with self._lock:
            return self._button_rect

    def get_sleep_button_rect(self):
        """Return ``(row, col_start, col_end)`` of the sleep button."""
        with self._lock:
            return self._sleep_button_rect

    def get_mode_button_rects(self):
        """Return ``{"active": rect|None, "afk": rect|None}`` spans."""
        with self._lock:
            return dict(self._mode_button_rects or {})

    def update(self, snapshot: dict):
        """Replace the cached snapshot and redraw promptly."""
        if not self.enabled:
            return
        with self._lock:
            self._snapshot = dict(snapshot or {})
            self.snapshot = self._snapshot
        self._request_redraw()

    def add_activity(self, msg, level="INFO", ts=None):
        """Append one bounded activity line (board dumps filtered)."""
        if not self.enabled:
            return
        try:
            text = str(msg if msg is not None else "").rstrip("\n")
        except Exception:
            return
        if not text.strip():
            return
        if _BOARD_HEADER_RE.match(text):
            return
        stripped = text.lstrip()
        if _RAW_SLOT_RE.match(text) and not stripped.startswith("->"):
            return
        clean = _clean_text(text)
        if not clean:
            return
        try:
            when = float(ts) if ts is not None else time.time()
        except (TypeError, ValueError):
            when = time.time()
        with self._lock:
            level = str(level or "INFO").upper()
            self.activity.append((when, level, clean))
            label, code, detail, key = _event(clean, level)
            count = 1
            if key:
                for old in reversed(self._events):
                    previous = old[4]
                    if not previous:
                        break  # never fold across a trade, cancellation or error
                    if previous[0] == key[0]:
                        if previous == key:
                            count += old[5]
                            self._events.remove(old)
                        break
            self._events.append((when, label, code, detail, key, count))
        self._request_redraw()

    def set_trace(self, line):
        """Set the current-operation string shown in the NOW footer."""
        if not self.enabled:
            return
        text = _clean_text(line, limit=100)
        with self._lock:
            self._trace = text
            self.trace = text
        if text:
            self._request_redraw()

    def _request_redraw(self):
        if not self.enabled:
            return
        with self._lock:
            started = self._started and not self._closed
            thread = self._thread
        if not started:
            return
        if thread is not None:
            try:
                self._wake.set()
            except Exception:
                pass
        else:
            # No refresh thread (refresh_s=0): draw synchronously.
            self.render_once()

    def _refresh_loop(self):
        timeout = self.refresh_s if self.refresh_s and self.refresh_s > 0 else 1.0
        while not self._stop.is_set():
            try:
                self._wake.wait(timeout=timeout)
            except Exception:
                pass
            if self._stop.is_set():
                break
            try:
                self._wake.clear()
            except Exception:
                pass
            self.render_once()

    # -- rendering ------------------------------------------------------
    def _style(self, text: str, code: str | None) -> str:
        if not code or not self._color_on or not text:
            return text
        return f"\x1b[{code}m{text}\x1b[0m"

    def render_once(self) -> str:
        """Write home/clear + one full frame to the original stream.

        Live redraws use the current wall clock (not the snapshot's last
        ``now``) so the header clock and AFK countdown tick every second
        between snapshot updates.
        """
        if not self.enabled:
            return ""
        try:
            frame = self.render(now=time.time())
            out = _HOME_CLEAR + frame
            with self._lock:
                stream = self._original_stream
                if stream is None:
                    stream = sys.stdout if self._proxy is None else self._saved_stdout
                if stream is not None:
                    stream.write(out)
                    flush = getattr(stream, "flush", None)
                    if callable(flush):
                        flush()
            return out
        except Exception:
            return ""

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.close()
        return False

    def render(self, snapshot=None, now=None, start_ts=None) -> str:
        """Build one plain/ANSI frame (pure; no I/O)."""
        with self._lock:
            snap = dict(snapshot if snapshot is not None else self._snapshot)
            activity = list(self._events)
            trace = self._trace
            cached_start = self.start_ts
        now_f = _f(now, 0.0) if now is not None else _f(snap.get("now"), 0.0)
        if not now_f:
            now_f = time.time()
        start_f = None
        for cand in (start_ts, snap.get("start_ts"), cached_start):
            if cand is not None:
                start_f = _f(cand, 0.0)
                break
        elapsed = max(0.0, now_f - (start_f or now_f))
        run_h = max(elapsed / 3600.0, 1.0 / 3600.0)
        clock = time.strftime("%a %d %b %H:%M:%S", time.localtime(now_f))

        try:
            cols, term_lines = shutil.get_terminal_size((120, 32))
        except Exception:
            cols, term_lines = 120, 32
        width = max(40, min(int(cols or 120), 118))
        height = min(32, int(term_lines or 32))
        content_w = width - 4

        def fit(segs, w):
            out, used = [], 0
            for text, code in segs:
                if used >= w:
                    break
                t = str(text)
                if used + len(t) > w:
                    t = _trunc(t, w - used)
                if t:
                    out.append((t, code))
                    used += len(t)
            return out

        def join(segs, w):
            fitted = fit(segs, w)
            s = "".join(self._style(t, c) for t, c in fitted)
            pad = max(0, w - sum(len(t) for t, _ in fitted))
            return s + " " * pad

        def box(segs, right=()):
            border = self._style("│", _CYAN)
            right_w = min(content_w, sum(len(t) for t, _ in right))
            return (border + " " + join(segs, content_w - right_w)
                    + join(right, right_w) + " " + border)

        def border_line(left, right):
            line = left + "─" * (width - 2) + right
            return self._style(line, _CYAN)

        def divider(title="", summary="", code=_DIM):
            if not title:
                return border_line("├", "┤")
            summary = _trunc(summary, content_w - len(title) - 5)
            tail = f" {summary} " if summary else ""
            rule = "─" * (width - len(title) - len(tail) - 6)
            return (self._style("├─ ", _CYAN) + self._style(title, "1;96")
                    + self._style(" " + rule, _CYAN) + self._style(tail, code)
                    + self._style("─┤", _CYAN))

        lines: list[str] = []
        lines.append(border_line("╭", "╮"))

        # Header -----------------------------------------------------
        rsn = _clean_text(snap.get("rsn")) or "?"
        world = snap.get("world")
        world_txt = _clean_text(world) or "?"
        status = _clean_text(snap.get("status") or "STARTING").upper()
        marker_paused = False
        if status == "RUNNING":
            paused_fn = self._paused_fn
            if callable(paused_fn):
                try:
                    marker_paused = bool(paused_fn())
                except Exception:
                    marker_paused = False
        paused_now = status == "PAUSED" or marker_paused
        display_status = "PAUSING" if (status == "RUNNING"
                                       and marker_paused) else status
        sleep_state = "idle"
        sleep_fn = getattr(self, "_sleep_state_fn", None)
        if callable(sleep_fn):
            try:
                value = str(sleep_fn() or "idle").strip().lower()
                if value in ("requested", "ready", "idle"):
                    sleep_state = value
            except Exception:
                sleep_state = "idle"
        live_word = "LIVE" if display_status == "RUNNING" else display_status
        head_left = [
            ("OSRS FLIPPER", f"{_BOLD};{_CYAN}"),
            (f" · {live_word} · {rsn} · World {world_txt}", _CYAN),
        ]
        head_plain = "".join(t for t, _ in head_left)
        if len(head_plain) + len(clock) >= content_w:
            clock = clock[-8:] if len(head_plain) + 9 <= content_w else ""
        lines.append(box(head_left, [(clock, _DIM)]))

        # Status line --------------------------------------------------
        dot_code = {"RUNNING": _GREEN, "HALTED": _RED, "PANIC": _RED, "PAUSED": _YELLOW,
                    "READ-ONLY": _YELLOW, "STARTING": _CYAN,
                    "PAUSING": _YELLOW}.get(display_status, _CYAN)
        pin_ok = snap.get("pin_ok")
        pin_segs = [("PIN ?", _DIM)] if pin_ok is None else [
            ("PIN ok", _GREEN) if pin_ok else ("PIN ISSUE", "1;31")]
        breaker = _clean_text(snap.get("breaker_reason") or "")
        status_segs = [
            ("● ", dot_code),
            (display_status, f"{_BOLD};{dot_code}"),
            ("   up " + (_fmt_uptime(elapsed) if start_f else "—"), None),
            (f"   cycles {_fmt_gp(snap.get('cycle_count'))}", _DIM),
        ]
        mode_raw = snap.get("mode")
        mode_key = None
        pending_mode = None
        _mrf = getattr(self, "_mode_request_fn", None)
        if callable(_mrf):
            try:
                _pv = _mrf()
                if _pv:
                    pending_mode = normalize_mode(_pv)
            except Exception:
                pending_mode = None
        if mode_raw:
            try:
                mode_key = normalize_mode(mode_raw)
            except ValueError:
                mode_key = None
            mode_lbl = MODE_LABELS.get(mode_key, _clean_text(mode_raw).upper())
            status_segs.append((f"   mode {mode_lbl}", _DIM))
            if pending_mode and pending_mode != mode_key:
                pending_lbl = MODE_LABELS.get(
                    pending_mode, _clean_text(pending_mode).upper())
                status_segs.append(
                    (f" · {pending_lbl} requested…",
                     f"{_BOLD};{_YELLOW}"))
            if (mode_key == MODE_AFK
                    and not (pending_mode and pending_mode != mode_key)
                    and snap.get("next_check_ts") is not None):
                try:
                    rem = max(0, int(math.ceil(
                        float(snap["next_check_ts"]) - now_f)))
                    rem_txt = _fmt_countdown(rem)
                    status_segs.append(
                        (f" · next offer update {rem_txt}",
                         f"{_BOLD};{_BRIGHT_CYAN}"))
                except (TypeError, ValueError, OverflowError):
                    pass
            if mode_key in MODE_CONSOLE_DOCS:
                status_segs.append(
                    (f" · {MODE_CONSOLE_DOCS[mode_key]}", _DIM))
        elif pending_mode:
            pending_lbl = MODE_LABELS.get(
                pending_mode, _clean_text(pending_mode).upper())
            status_segs.append(
                (f"   mode {pending_lbl} requested…",
                 f"{_BOLD};{_YELLOW}"))
        if width < 49:
            lines.append(box(status_segs))
            status_segs = []
        lines.append(box(status_segs, pin_segs))
        if breaker:
            lines.append(box([("! BREAKER   ", "1;31"), (breaker, _RED)]))
        # Mode documentation row (all three modes, current highlighted)
        # on normal/tall consoles; short consoles keep the activity feed
        # and still show the current mode description in the status row.
        if height >= 27:
            mode_prefix = [("MODES", f"{_BOLD};{_CYAN}"), ("  ", None)]
            mode_parts = []
            for _key in (MODE_ACTIVE, MODE_AFK, MODE_SLEEP):
                _cur = mode_key == _key
                mode_parts.append([
                    (MODE_LABELS[_key], f"{_BOLD};{_GREEN}" if _cur else _DIM),
                    (" " + MODE_CONSOLE_DOCS[_key],
                     None if _cur else _DIM),
                ])
            _sep = [(" · ", _DIM)]
            mode_docs = (mode_prefix + mode_parts[0] + _sep + mode_parts[1]
                         + _sep + mode_parts[2])
            if sum(len(t) for t, _ in mode_docs) <= content_w:
                lines.append(box(mode_docs))
            else:
                lines.append(box(mode_prefix + mode_parts[0] + _sep
                                 + mode_parts[1]))
                lines.append(box([(" " * len("MODES  "), None)]
                                 + mode_parts[2]))

        # Core stats ---------------------------------------------------
        equity_f = _f(snap.get("equity")) if snap.get("equity") is not None else None
        committed_f = _f(snap.get("committed")) if snap.get("committed") is not None else None
        exposure = snap.get("exposure_pct")
        if exposure is None and equity_f and committed_f is not None and equity_f > 0:
            exposure = committed_f / equity_f * 100.0
        exposure_txt = f"{_f(exposure):.1f}%" if exposure is not None else "—"
        held_basis = snap.get("held_basis_gp")
        held_stacks = _fmt_gp(snap.get("held_stacks"))
        legend_parts = []
        if start_f:
            legend_parts.append("Run since " + _fmt_since(start_f, now_f))
        if snap.get("session_start_ts") is not None:
            legend_parts.append("Session since "
                                + _fmt_since(snap["session_start_ts"], now_f))
        lines.append(divider("REALIZED P&L", "  ·  ".join(legend_parts)))
        for period, name in (("run", "Run"), ("session", "Session")):
            value = snap.get("pnl_" + period)
            hours = run_h if period == "run" and elapsed else None
            if period == "session" and snap.get("session_start_ts") is not None:
                hours = max(0, now_f - _f(snap["session_start_ts"], now_f)) / 3600
            rate = _f(value) / hours if hours and value is not None else None
            wins, losses = snap.get("wins_" + period), snap.get("losses_" + period)
            decided = _i(wins) + _i(losses)
            win = f"{_i(wins) / decided:.0%}" if decided and None not in (wins, losses) else "—"
            code = _signed_code(_f(value))
            row = [(name.ljust(8), _CYAN), (_fmt_signed(value).rjust(12), "1;" + code),
                   (" gp", _DIM), (_fmt_signed(rate).rjust(13), code), (" gp/h", _DIM)]
            if width >= 70:
                row += [(f"    W {_fmt_gp(wins)} · L {_fmt_gp(losses)}", None),
                        (f"   {win:>4} win", _DIM)]
            if period == "run":
                if rate is not None and equity_f and equity_f > 0 and width >= 89:
                    row += [("    ROI ", _DIM), (f"{rate / equity_f:+.2%}/h", code)]
                untracked = snap.get("untracked_run")
                if width >= 106 or _i(untracked):
                    lines.append(box(row, [(f"  untracked {_fmt_gp(untracked)}", _YELLOW if untracked else _DIM)]))
                    continue
            elif width >= 106 and hours:
                row += [(f"    over {_fmt_uptime(hours * 3600)}", _DIM)]
            lines.append(box(row))

        used, cap, runs = (snap.get(k) for k in ("probe_spend", "probe_cap", "probe_rows"))
        probe = f"Probe {_fmt_gp(used)}/{_fmt_gp(cap)} gp ({_fmt_gp(runs)} runs)"
        budget_code = _YELLOW if cap is not None and _i(used) >= _i(cap) else None
        if len(probe) + 12 > content_w:
            lines.append(box([(probe, budget_code)]))
        else:
            lines.append(divider("CAPITAL", probe, budget_code))
        for label, amount, other, balance, suffix in (
            ("Cash", snap.get("coins"), "Committed", committed_f, exposure_txt),
            ("Equity", equity_f, "Held basis", held_basis, f"{held_stacks} stacks"),
        ):
            gap = " " * max(2, content_w // 2 - 35)
            left = [(label.ljust(8), _DIM), (_fmt_gp(amount).rjust(12), _BOLD), (" gp" + gap, _DIM)]
            right = [(other.ljust(12), _DIM), (_fmt_gp(balance).rjust(13), None),
                     (" gp  ·  " + suffix, _DIM)]
            if width < 71:
                lines.append(box(left))
                left = []
            lines.append(box(left + right))
        if snap.get("unrealized_gp") is not None:
            u = _f(snap.get("unrealized_gp"))
            u_code = _signed_code(u)
            lines.append(box([
                ("Open P&L".ljust(13), _DIM),
                (_fmt_signed(u).rjust(12), "1;" + u_code),
                (" gp", _DIM),
                ("  (after-tax mark vs open basis)", _DIM),
            ]))

        # Slots ----------------------------------------------------------
        slots_in = snap.get("slots") or []
        by_slot: dict[int, dict] = {}
        if isinstance(slots_in, dict):
            iterable = list(slots_in.values())
        else:
            iterable = list(slots_in)
        for idx, entry in enumerate(iterable):
            if not isinstance(entry, dict):
                continue
            s_no = entry.get("slot")
            s_no = _i(s_no, idx) if s_no is not None else idx
            by_slot[s_no] = entry
        states = [_clean_text(by_slot.get(i, {}).get("state")).upper() or "—" for i in range(3)]
        summary = "   ·   ".join(f"{states.count(s)} {s.lower()}" for s in dict.fromkeys(states) if s != "—")
        lines.append(divider("GE SLOTS", summary, _YELLOW if "EMPTY" in states else _DIM))
        bar_w = 18 if width >= 112 else 10 if width >= 94 else 6
        state_w = max(8, min(15, max(map(len, states))))
        qty_w = 15 if width >= 99 else 11
        tag_w = 12 if width >= 92 else 7
        price_w = 11 if width >= 96 else 8
        item_w = max(6, content_w - (4 + state_w + price_w + qty_w + bar_w + tag_w + 16))

        def slot_row(num, state, item, price, qty, bar, pct, tag, code):
            return box([(num.ljust(4), _BOLD), (_trunc(state, state_w).ljust(state_w), code),
                        ("  ", None), (_trunc(item, item_w).ljust(item_w), None),
                        (" " + _trunc(price, price_w).ljust(price_w), None),
                        ("  " + _trunc(qty, qty_w).rjust(qty_w), None),
                        ("   ", None), (bar, code), (pct.rjust(6), code),
                        ("  " + tag, _DIM if tag == "ACTIVE" else _CYAN)])

        progress = "Progress" if bar_w >= 8 else "Fill"
        lines.append(slot_row("#", "State", "Item", "Price", "Filled", progress.ljust(bar_w),
                              "%", "Plan", None))
        for s_no in (0, 1, 2):
            entry = by_slot.get(s_no) or {}
            state = states[s_no]
            code = _STATE_CODES.get(state)
            if code is None:
                code = _RED if state.startswith("CANCELLED") else _CYAN
            if state in ("EMPTY", "—"):
                lines.append(box([
                    (f"S{s_no}  ", _BOLD),
                    (state.ljust(state_w), _YELLOW),
                    ("  awaiting slot filler" if state == "EMPTY" else "  unavailable", _DIM),
                ]))
                continue
            item = entry.get("item") or entry.get("itemName") \
                or entry.get("name")
            if not item:
                iid = entry.get("item_id", entry.get("itemId"))
                item = f"item {iid}" if iid is not None else "—"
            item = _clean_text(item)
            price = entry.get("price")
            price_txt = f"@{_i(price):,}" if price is not None else "—"
            done = _i(entry.get("done"))
            total = _i(entry.get("total"))
            qty_txt = f"{_fmt_gp(entry.get('done'))}/{_fmt_gp(entry.get('total'))}"
            if len(qty_txt) > qty_w:
                qty_txt = qty_txt.replace(",", "")
            bar, pct_txt = "—".ljust(bar_w), "—"
            if total > 0 and entry.get("done") is not None:
                pct = 100 * done / total
                pct_txt = "<1%" if 0 < pct < 1 else ">99%" if 99 < pct < 100 else f"{pct:.0f}%"
                filled = max(0, min(bar_w, done * bar_w // total))
                bar = "█" * filled
                if 0 < done < total and done * bar_w % total:
                    bar += "▌"
                bar = bar.ljust(bar_w, "░")
            horizon = str(entry.get("horizon") or "").strip().lower()
            tag = _HORIZON_TAGS.get(horizon, "ACTIVE")
            if tag_w < 12:
                tag = tag.replace("PATIENT ", "P. ")
            lines.append(slot_row(f"S{s_no}", state, item, price_txt, qty_txt, bar, pct_txt, tag, code))

        # Summary in words (under the Activity feed) --------------------
        summary_text = _session_summary(
            snap, now_f, display_status, by_slot, states,
            elapsed / 3600.0 if elapsed else 0.0)
        summary_all = []
        if summary_text:
            summary_all = textwrap.wrap(
                summary_text, width=max(12, content_w),
                break_long_words=True, break_on_hyphens=False) or [summary_text]
        summary_compact = _session_summary_compact(
            snap, now_f, display_status, by_slot, states,
            elapsed / 3600.0 if elapsed else 0.0,
            max_len=max(8, content_w))
        # Budget layout: SUMMARY text always sits BELOW its header.
        # Fixed tail = ACTIVITY divider + SUMMARY divider/body + optional
        # blank divider + NOW + footer + bottom border.  Use the full
        # paragraph when it leaves at least one activity row; otherwise
        # use one compact summary line below the SUMMARY header (dropping
        # the blank divider first if the console is very short).
        avail = height - len(lines)
        summary_mode = None
        summary_lines = []
        trail_div = True
        max_feed = 0
        if summary_text:
            full_body = list(summary_all)
            feed_full = avail - 6 - len(full_body)
            if feed_full >= 1:
                summary_mode = "full"
                summary_lines = full_body
                trail_div = True
                max_feed = feed_full
            else:
                feed_c_trail = avail - 7
                if feed_c_trail >= 1:
                    summary_mode = "compact"
                    trail_div = True
                    max_feed = feed_c_trail
                elif avail - 6 >= 0:
                    summary_mode = "compact"
                    trail_div = False
                    max_feed = max(0, avail - 6)
                else:
                    summary_mode = None
                    trail_div = False
                    max_feed = max(0, avail - 4)
        else:
            if avail - 6 >= 0:
                trail_div = True
                max_feed = avail - 6
            else:
                trail_div = False
                max_feed = max(0, avail - 4)

        # Activity feed --------------------------------------------------
        feed = activity[-max_feed:] if max_feed else []
        repeats = sum(event[5] - 1 for event in feed)
        noun = "repeat" if repeats == 1 else "repeats"
        legend = f"{repeats} {noun} folded   ·   latest time shown" if repeats else ""
        lines.append(divider("ACTIVITY", legend))
        if not activity and max_feed:
            lines.append(box([("waiting for first cycle…", _DIM)]))
        for when, label, code, body, _, count in feed:
            stamp = time.strftime("%H:%M:%S", time.localtime(_f(when, now_f)))
            summarized = label in ("STALL", "HOLD", "RELIST", "CANCEL")
            if count > 1:
                label += f" x{count}"
            prefix = label.ljust(8) + " "
            if summarized:
                # Drop whole trailing details before cutting a price in half.
                while len(body) > content_w - 10 - len(prefix) and body.count(" · ") > 1:
                    body = body.rsplit(" · ", 1)[0]
            lines.append(box([(stamp + "  ", _DIM), (prefix, "1;" + code),
                              (body, _RED if code == _RED else None)]))

        if summary_mode == "full":
            lines.append(divider("SUMMARY"))
            for sline in summary_lines:
                lines.append(box([(sline, None)]))
        elif summary_mode == "compact":
            lines.append(divider("SUMMARY"))
            lines.append(box([(_trunc(summary_compact, content_w), None)]))

        if trail_div:
            lines.append(divider())

        # NOW footer + mode/sleep/pause buttons + hint ------------------
        if pending_mode and (mode_key is None or pending_mode != mode_key):
            pending_lbl = MODE_LABELS.get(
                pending_mode, _clean_text(pending_mode).upper())
            now_text = (f"{pending_lbl} requested — applying at next "
                        f"safe cycle boundary")
        else:
            now_text = _clean_text(trace or snap.get("phase") or status, limit=100)
        button_txt = "[P RESUME]" if paused_now else "[P PAUSE]"
        lines.append(box([("NOW  ", "1;96"), (now_text, _BOLD)]))
        if sleep_state == "requested":
            sleep_txt = "[S CANCEL]"
        elif sleep_state == "ready":
            sleep_txt = "[S WAKE]"
        else:
            sleep_txt = "[S SLEEP]"
        btn_style = _GREEN if paused_now else _YELLOW
        sleep_style = (_YELLOW if sleep_state == "requested"
                       else _GREEN if sleep_state == "ready" else _CYAN)
        mode_active_txt = "[A ACTIVE]"
        mode_afk_txt = "[F AFK]"
        active_style = _GREEN if mode_key == MODE_ACTIVE else _CYAN
        afk_style = _GREEN if mode_key == MODE_AFK else _CYAN
        if pending_mode == MODE_ACTIVE and pending_mode != mode_key:
            active_style = _YELLOW
        if pending_mode == MODE_AFK and pending_mode != mode_key:
            afk_style = _YELLOW
        btn_sep = " "
        show_mode_buttons = content_w >= 86
        mode_btn_span = (len(sleep_txt) + len(btn_sep) + len(button_txt))
        if show_mode_buttons:
            mode_btn_span += (len(mode_active_txt) + len(btn_sep)
                              + len(mode_afk_txt) + len(btn_sep))
        hint_rest = " · F9 panic · full history in flipper/debug/logs"
        if mode_btn_span + len(hint_rest) > content_w:
            hint_rest = " · F9 panic · full history in logs"
        if mode_btn_span + len(hint_rest) > content_w:
            hint_rest = " · F9 panic · logs"
        if mode_btn_span + len(hint_rest) > content_w:
            hint_rest = " · F9"
        if mode_btn_span + len(hint_rest) > content_w:
            hint_rest = ""
        footer_row = len(lines)
        run_txt = _clean_text(snap.get("run_id") or self.run_id)
        right_segs = []
        spans = {}
        _off = 0

        def _add_seg(txt, style, key=None):
            nonlocal _off
            if key is not None:
                spans[key] = (_off, _off + len(txt) - 1)
            right_segs.append((txt, style))
            _off += len(txt)

        if show_mode_buttons:
            _add_seg(mode_active_txt, f"{_BOLD};{active_style}", "active")
            _add_seg(btn_sep, None)
            _add_seg(mode_afk_txt, f"{_BOLD};{afk_style}", "afk")
            _add_seg(btn_sep, None)
        _add_seg(sleep_txt, f"{_BOLD};{sleep_style}", "sleep")
        _add_seg(btn_sep, None)
        _add_seg(button_txt, f"{_BOLD};{btn_style}", "pause")
        _add_seg(hint_rest, _DIM)
        right_plain = "".join(t for t, _ in right_segs)
        right_w = min(content_w, len(right_plain))
        lines.append(box([(_trunc(run_txt, content_w - right_w - 2), _DIM)],
                         right_segs))

        lines.append(border_line("╰", "╯"))
        # Record the visible (ANSI-stripped) button cell spans for the
        # console mouse handler.  Layout: border(1) + space(1) + content.
        right_c0 = 2 + content_w - right_w

        def _rect_for(key):
            span = spans.get(key)
            if span is None:
                return None
            c0 = right_c0 + span[0]
            c1 = right_c0 + span[1]
            if c1 >= 2 + content_w:
                return None
            return (footer_row, c0, c1)

        sleep_rect = _rect_for("sleep")
        pause_rect = _rect_for("pause")
        mode_rects = {"active": _rect_for("active"),
                      "afk": _rect_for("afk")}
        with self._lock:
            self._sleep_button_rect = sleep_rect
            self._button_rect = pause_rect
            self._mode_button_rects = mode_rects
        return "\n".join(lines)


class DashboardLogHandler(logging.Handler):
    """Logging handler that mirrors records into the dashboard feed.

    Never writes raw log lines to stdout; the rotating file handler
    (installed alongside by ``setup_logging``) remains the historical
    record.  Board-dump filtering lives in ``Dashboard.add_activity``.
    """

    def __init__(self, dashboard: Dashboard, level=logging.NOTSET):
        super().__init__(level)
        self.dashboard = dashboard
        self._dashboard = dashboard

    def emit(self, record):
        try:
            msg = record.getMessage()
        except Exception:
            return
        try:
            self.dashboard.add_activity(
                msg, level=getattr(record, "levelname", "INFO"),
                ts=getattr(record, "created", None))
        except Exception:
            pass
