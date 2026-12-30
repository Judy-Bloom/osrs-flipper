"""Offline tests for the live redrawing dashboard (flipper/dashboard.py).

No tty, no threads (refresh_s=0), no Windows console calls beyond the
best-effort VT enable (ignored on redirected handles).  sys.stdout is
always restored in finally blocks.
"""
import io
import logging
import logging.handlers
import os
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flipper.dashboard import Dashboard, DashboardLogHandler  # noqa: E402

NOW = 1798800000  # fixed anchor; clock asserted via strftime(localtime)
START = NOW - 3600


def _snap(**over):
    snap = {
        "now": NOW,
        "start_ts": START,
        "mode": "awake",
        "rsn": "Tester",
        "world": 301,
        "coins": 1234567,
        "equity": 2000000,
        "committed": 500000,
        "held_basis_gp": 300000,
        "held_stacks": 3,
        "probe_spend": 500,
        "probe_cap": 2000,
        "probe_rows": 2,
        "pnl_run": 3600,
        "wins_run": 5,
        "losses_run": 1,
        "untracked_run": 2,
        "pnl_session": 1800,
        "session_start_ts": NOW - 1800,
        "wins_session": 3,
        "losses_session": 0,
        "slots": [
            {"slot": 0, "state": "BUYING", "item": "Dragon bones",
             "price": 1024, "done": 12, "total": 100, "horizon": "patient"},
            {"slot": 1, "state": "SELLING", "item": "Shark",
             "price": 900, "done": 0, "total": 10,
             "horizon": "patient_sell"},
            {"slot": 2, "state": "EMPTY", "item": None, "price": None,
             "done": 0, "total": 0, "horizon": None},
        ],
        "status": "RUNNING",
        "breaker_reason": "",
        "cycle_count": 42,
        "pin_ok": True,
        "phase": "placing buys",
        "run_id": "run-test",
    }
    snap.update(over)
    return snap


def _plain(snap=None, **kw):
    d = Dashboard(stream=io.StringIO(), color=False, start_ts=START,
                  refresh_s=0, **kw)
    return d.render(snap if snap is not None else _snap())


class RenderTest(unittest.TestCase):
    def test_core_stats_and_hourly_math(self):
        frame = _plain()
        clock = time.strftime("%a %d %b %H:%M:%S", time.localtime(NOW))
        for needle in ("OSRS FLIPPER", "LIVE", "Tester", "World 301",
                       clock, "01:00:00", "RUNNING", "PIN ok",
                       "cycles 42",
                       "1,234,567", "2,000,000", "500,000", "25.0%",
                       "300,000", "3 stacks",
                       # pnl 3600 over exactly 1h -> +3,600 gp/h
                       "+3,600 gp/h", "ROI +0.18%/h",
                       "W 5", "L 1", "83%", "untracked 2",
                       "+1,800", "500/2,000 gp (2 runs)",
                       "SUMMARY", "Running normally.",
                       "Run since", "Session since"):
            self.assertIn(needle, frame)
        self.assertNotIn("BANK untouched", frame)

    def test_summary_explains_session_and_slots(self):
        frame = _plain()
        norm = " ".join(frame.replace("│", " ").split())
        for needle in (
                "Session is +1,800 gp (+3,600 gp/h) with 3 wins, 0 losses",
                "this run is +3,600 gp (+3,600 gp/h) with 5 wins, 1 loss",
                "2 of 3 GE slots are busy (1 buying, 1 selling); 1 empty",
                "Dragon bones is furthest along at 12%",
                "the other offer is still open"):
            self.assertIn(needle, norm)

    def test_summary_reflects_alerts_and_pauses(self):
        halted = _plain(_snap(status="HALTED", pin_ok=False,
                              breaker_reason="loss breaker tripped"))
        self.assertIn("Trading is HALTED by the breaker", halted)
        self.assertIn("no new buys until reviewed", halted)
        paused = _plain(_snap(status="PAUSED", phase="paused"))
        self.assertIn("Paused at a safe boundary; offers are untouched.", paused)
        paused_marker = _plain(_snap(status="RUNNING", phase="cycle"),
                               paused_fn=lambda: True)
        self.assertIn("Pause requested; waiting for the next safe boundary.",
                      paused_marker)

    def test_price_column_is_left_aligned(self):
        lines = _plain().splitlines()
        header = next(line for line in lines if "Price" in line and "Filled" in line)
        col = header.index("Price")
        start = lines.index(header)
        end = next(i for i in range(start + 1, len(lines))
                   if "ACTIVITY" in lines[i])
        rows = [line for line in lines[start + 1:end]
                if "Dragon bones" in line or "Shark" in line]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0].index("@1,024"), col)
        self.assertEqual(rows[1].index("@900"), col)

    def test_negative_pnl_and_no_decided_trades(self):
        frame = _plain(_snap(pnl_run=-1260, wins_run=0, losses_run=0,
                             pnl_session=-600))
        self.assertIn("-1,260 gp/h", frame)
        self.assertIn("— win", frame)
        self.assertNotIn("+3,600 gp/h", frame)

    def test_slots_rows_and_empty_fallback(self):
        frame = _plain()
        for needle in ("S0", "BUYING", "Dragon bones", "@1,024",
                       "12/100", "12%", "PATIENT BUY", "█", "░",
                       "SELLING", "PATIENT SELL", "S2", "EMPTY",
                       "awaiting slot filler"):
            self.assertIn(needle, frame)

    def test_halted_status_and_breaker_reason(self):
        frame = _plain(_snap(status="HALTED", pin_ok=False,
                             breaker_reason="loss breaker tripped"))
        self.assertIn("HALTED", frame)
        self.assertIn("PIN ISSUE", frame)
        self.assertIn("loss breaker tripped", frame)

    def test_paused_status_keeps_slots_visible(self):
        frame = _plain(_snap(status="PAUSED", phase="paused"))
        self.assertIn("OSRS FLIPPER · PAUSED", frame)
        self.assertIn("PAUSED", frame)
        self.assertIn("Dragon bones", frame)
        self.assertIn("Shark", frame)

    def _button_from(self, d, frame):
        row, c0, c1 = d.get_button_rect()
        lines = frame.splitlines()
        visible = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", lines[row])
        return row, c0, c1, visible[c0:c1 + 1]

    def _sleep_button_from(self, d, frame):
        row, c0, c1 = d.get_sleep_button_rect()
        lines = frame.splitlines()
        visible = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", lines[row])
        return row, c0, c1, visible[c0:c1 + 1]

    def test_sleep_button_rect_states_and_layout(self):
        state = {"value": "idle"}
        d = Dashboard(stream=io.StringIO(), color=False, start_ts=START,
                      refresh_s=0, sleep_state_fn=lambda: state["value"])
        frame = d.render(_snap())
        s_row, s0, s1, s_label = self._sleep_button_from(d, frame)
        p_row, p0, p1, p_label = self._button_from(d, frame)
        self.assertEqual((s_label, p_label), ("[S SLEEP]", "[P PAUSE]"))
        self.assertEqual(s_row, p_row)
        self.assertLess(s1, p0)  # side by side, no overlap
        self.assertIn("F9 panic", frame.splitlines()[p_row])
        self.assertIn("full history in flipper/debug/logs",
                      frame.splitlines()[p_row])
        for value, expected in (("requested", "[S CANCEL]"),
                                ("ready", "[S WAKE]"),
                                ("bogus", "[S SLEEP]")):
            state["value"] = value
            frame = d.render(_snap(status="PAUSED" if value == "ready" else "RUNNING"))
            self.assertEqual(self._sleep_button_from(d, frame)[3], expected)
        def boom():
            raise RuntimeError("state read failed")
        db = Dashboard(stream=io.StringIO(), color=False, start_ts=START,
                       refresh_s=0, sleep_state_fn=boom)
        self.assertIn("[S SLEEP]", db.render(_snap()))
        # Color mode keeps the same visible cell spans for both buttons.
        dc = Dashboard(stream=io.StringIO(), color=True, start_ts=START,
                       refresh_s=0)
        frame_c = dc.render(_snap())
        self.assertEqual(self._sleep_button_from(dc, frame_c)[1:3], (s0, s1))
        self.assertEqual(self._button_from(dc, frame_c)[1:3], (p0, p1))

    def test_pause_button_rect_running_and_paused(self):
        d = Dashboard(stream=io.StringIO(), color=False, start_ts=START,
                      refresh_s=0)
        frame = d.render(_snap())
        row, c0, c1, label = self._button_from(d, frame)
        self.assertEqual(label, "[P PAUSE]")
        self.assertIn("F9 panic", frame.splitlines()[row])
        self.assertIn("full history in flipper/debug/logs",
                      frame.splitlines()[row])
        # Color mode must keep the same visible cell span.
        dc = Dashboard(stream=io.StringIO(), color=True, start_ts=START,
                       refresh_s=0)
        frame_c = dc.render(_snap(status="PAUSED", phase="paused"))
        row_c, c0_c, c1_c, label_c = self._button_from(dc, frame_c)
        self.assertEqual(label_c, "[P RESUME]")
        self.assertIn("PAUSED", frame_c)
        # Add activity lines; the footer row shifts and the rect follows.
        for i in range(4):
            d.add_activity(f"event {i}")
        frame2 = d.render(_snap())
        row2, c0_2, c1_2, label2 = self._button_from(d, frame2)
        self.assertEqual(label2, "[P PAUSE]")
        self.assertGreater(row2, row)
        self.assertEqual((c0_2, c1_2), (c0, c1))

    def test_pause_marker_pending_shows_pausing_and_resume_button(self):
        state = {"paused": False}
        d = Dashboard(stream=io.StringIO(), color=False, start_ts=START,
                      refresh_s=0, paused_fn=lambda: state["paused"])
        frame = d.render(_snap())
        self.assertIn("RUNNING", frame)
        self.assertIn("[P PAUSE]", frame)
        state["paused"] = True
        frame = d.render(_snap())
        self.assertIn("PAUSING", frame)
        self.assertIn("[P RESUME]", frame)
        row, c0, c1, label = self._button_from(d, frame)
        self.assertEqual(label, "[P RESUME]")
        state["paused"] = False
        frame = d.render(_snap())
        self.assertNotIn("PAUSING", frame)
        self.assertNotIn("[P RESUME]", frame)
        d.request_redraw()  # safe no-op outside start()

    def test_lines_bounded_by_width(self):
        frame = _plain()
        lines = frame.splitlines()
        self.assertLessEqual(len(lines), 32)
        for line in lines:
            self.assertLessEqual(len(line), 118)

    def test_resize_keeps_alerts_controls_and_history(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("NO_COLOR", None)
            d = Dashboard(color=True, refresh_s=0)
        for n in range(20):
            d.add_activity(f"check {n}", ts=NOW)
        d.set_trace("line 1\nline 2" + "!" * 100)
        for cols, rows in ((118, 32), (96, 24), (80, 22), (64, 25)):
            with self.subTest(cols=cols), mock.patch(
                    "flipper.dashboard.shutil.get_terminal_size", return_value=(cols, rows)):
                frame = d.render(_snap(status="PAUSED", pin_ok=False, rsn="x" * 200,
                                       breaker_reason="PANIC " + "!" * 200))
                self.assertIn("\x1b[", frame)
                plain = re.sub(r"\x1b\[[0-9;]*m", "", frame)
                self.assertLessEqual(len(plain.splitlines()), rows)
                self.assertEqual({len(line) for line in plain.splitlines()}, {cols})
                self.assertEqual(self._button_from(d, frame)[3], "[P RESUME]")
                self.assertEqual(self._sleep_button_from(d, frame)[3], "[S SLEEP]")
                for text in ("PANIC", "PIN ISSUE", "F9 panic",
                             "500/2,000",
                             "SUMMARY", "Paused"):
                    self.assertIn(text, plain)
                if cols >= 80:
                    self.assertIn("full history in flipper/debug/logs", plain)
                else:
                    self.assertIn("full history in logs", plain)
                self.assertNotIn("BANK untouched", plain)
                self.assertIn("check 19", plain)
                if cols == 118 and rows == 32:
                    self.assertIn("Paused at a safe boundary", plain)
                else:
                    self.assertIn("Paused safely", plain)

    def test_compact_summary_on_short_console(self):
        d = Dashboard(stream=io.StringIO(), color=False, start_ts=START,
                      refresh_s=0)
        for i in range(6):
            d.add_activity(f"event {i}", ts=NOW - 10 + i)
        with mock.patch("flipper.dashboard.shutil.get_terminal_size",
                        return_value=(118, 23)):
            frame = d.render(_snap())
        lines = frame.splitlines()
        self.assertLessEqual(len(lines), 23)
        self.assertEqual({len(line) for line in lines}, {118})
        self.assertIn("SUMMARY", frame)
        self.assertIn("Running normally; Session +1,800 gp", frame)
        self.assertIn("event 5", frame)
        self.assertNotIn("check 19", frame)
        self.assertNotIn("with 0 losses", frame)

    def test_fractional_fills_and_missing_slot(self):
        frame = _plain(_snap(slots=[
            dict(slot=0, state="SELLING", item="Ore", done=4, total=931),
            dict(slot=1, state="BUYING", item="Bar", done=999, total=1000)]))
        for token in ("<1%", ">99%", "4/931", "999/1,000", "unavailable"):
            self.assertIn(token, frame)
        self.assertNotIn("EMPTY", frame)
        self.assertNotIn("100%", frame.split("GE SLOTS", 1)[1])

    def test_absent_fields_are_unknown(self):
        frame = _plain({})
        self.assertIn("PIN ?", frame)
        self.assertNotIn("+0 gp", frame)
        self.assertNotIn("PIN ISSUE", frame)
        self.assertIn("Probe —/—", frame)

    def test_color_modes(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("NO_COLOR", None)
            colored = Dashboard(stream=io.StringIO(), color=True,
                                start_ts=START).render(_snap())
        self.assertIn("\x1b[", colored)
        plain = _plain()
        self.assertNotIn("\x1b[", plain)
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            nocolor = Dashboard(stream=io.StringIO(), color=True,
                                start_ts=START).render(_snap())
        self.assertNotIn("\x1b[", nocolor)


class ActivityTest(unittest.TestCase):
    def test_matching_checks_fold_across_slots_but_stop_at_trade(self):
        d = Dashboard(color=False)
        check = ("-> STALL slot 0: early off-market sell Ring @379 "
                 "(5m avg_high 377) flat 3.7m - no safe step "
                 "(step to 375 would not clear held margin floor over cost 368)")
        d.add_activity(check, ts=NOW - 90)
        d.add_activity(check.replace("slot 0", "slot 1"), ts=NOW - 60)
        d.add_activity(check.replace("3.7m", "4.8m"), ts=NOW - 30)
        d.add_activity("-> cancelled sell", ts=NOW)
        d.add_activity(check, ts=NOW)
        d.add_activity(check.replace("375", "374"), ts=NOW)
        frame = d.render(_snap())
        self.assertEqual(frame.count("STALL x2"), 1)
        self.assertEqual(frame.count("floor blocks 375"), 3)
        self.assertIn("floor blocks 374", frame)
        line = next(s for s in frame.splitlines() if "STALL x2" in s)
        self.assertIn("flat 4.8m", line)
        self.assertIn(time.strftime("%H:%M:%S", time.localtime(NOW - 30)), line)
        self.assertEqual(len(d.activity), 6)
        self.assertEqual(frame, d.render(_snap()))

    def test_error_outranks_action_prefix(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("NO_COLOR", None)
            d = Dashboard(color=True)
        d.add_activity("-> RISK BREAKER: halted new buys", "ERROR", NOW)
        d.add_activity("-> probe NOT Bridge-verified", "INFO", NOW)
        frame = d.render(_snap())
        self.assertEqual(frame.count("\x1b[1;31mERROR"), 2)
        self.assertNotIn("->", frame)

    def test_activity_filter_order_and_truncation(self):
        d = Dashboard(stream=io.StringIO(), color=False, start_ts=START,
                      refresh_s=0)
        d.add_activity("[13:31:05] coins=1,000 mode=awake")   # board header
        d.add_activity("  slot 0: BUYING Dragon bones @1024 0/9")
        d.add_activity("  slot 1: EMPTY")
        d.add_activity("  -> slot 0: bought Dragon bones — because: margin ok")
        d.add_activity("patient bid placed")
        d.add_activity("z" * 500)
        frame = d.render(_snap())
        self.assertNotIn("coins=1,000", frame)
        self.assertNotIn("BUYING Dragon bones @1024", frame)
        self.assertIn("bought Dragon bones", frame)
        self.assertIn("▸", frame)
        self.assertIn("patient bid placed", frame)
        self.assertIn("…", frame)
        self.assertLess(frame.index("bought Dragon bones"),
                        frame.index("patient bid placed"))
        for line in frame.splitlines():
            self.assertLessEqual(len(line), 118)

    def test_activity_deque_bounded(self):
        d = Dashboard(stream=io.StringIO(), color=False, refresh_s=0)
        for i in range(25):
            d.add_activity(f"event {i}")
        self.assertEqual(len(d.activity), 10)
        self.assertIn("event 24", d.render(_snap()))
        self.assertNotIn("event 0", d.render(_snap()))

    def test_empty_feed_waits(self):
        self.assertIn("waiting for first cycle…", _plain())


class LifecycleTest(unittest.TestCase):
    def test_update_writes_home_clear_each_time_and_close_idempotent(self):
        fake = io.StringIO()
        d = Dashboard(stream=fake, color=False, start_ts=START,
                      refresh_s=0)
        d.start()
        try:
            d.update(_snap())
            out = fake.getvalue()
            self.assertTrue(out.startswith("\x1b[H\x1b[J"))
            self.assertIn("OSRS FLIPPER", out)
            fake.seek(0)
            fake.truncate(0)
            d.add_activity("hello dashboard")
            out2 = fake.getvalue()
            self.assertTrue(out2.startswith("\x1b[H\x1b[J"))
            self.assertIn("hello dashboard", out2)
            # Each write is a fresh full frame, not an append of lines.
            self.assertEqual(out2.count("\x1b[H\x1b[J"), 1)
        finally:
            d.close()
        after_first = fake.getvalue()
        d.close()  # idempotent: no second newline/write
        self.assertEqual(fake.getvalue(), after_first)
        self.assertTrue(after_first.endswith("\n"))

    def test_stdout_proxy_captures_trace_and_restores(self):
        saved = sys.stdout
        fake = io.StringIO()
        d = Dashboard(stream=fake, color=False, start_ts=START,
                      refresh_s=0, redirect_stdout=True)
        try:
            d.start()
            self.assertIsNot(sys.stdout, saved)
            print("typing price 12345")
            self.assertIn("typing price 12345", d.render(_snap()))
            self.assertIn("NOW", d.render(_snap()))
        finally:
            d.close()
            if sys.stdout is not saved:
                sys.stdout = saved
        self.assertIs(sys.stdout, saved)

    def test_disabled_is_noop_and_touches_nothing(self):
        saved = sys.stdout
        fake = io.StringIO()
        d = Dashboard(stream=fake, color=False, refresh_s=0,
                      redirect_stdout=True, enabled=False)
        d.start()
        d.update(_snap())
        d.add_activity("never shown")
        d.set_trace("never shown")
        d.render_once()
        d.close()
        d.close()
        self.assertEqual(fake.getvalue(), "")
        self.assertIs(sys.stdout, saved)
        self.assertNotIn("\x1b[", d.render(_snap()))


class LogHandlerTest(unittest.TestCase):
    def test_handler_feeds_activity_file_unaffected(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "run.log"
            logger = logging.getLogger("flipper-test-dashboard")
            logger.setLevel(logging.INFO)
            logger.propagate = False
            fh = logging.handlers.RotatingFileHandler(
                path, maxBytes=100000, backupCount=1, encoding="utf-8")
            d = Dashboard(stream=io.StringIO(), color=False,
                          start_ts=START, refresh_s=0)
            logger.addHandler(fh)
            logger.addHandler(DashboardLogHandler(d))
            try:
                logger.info("hello activity")
                logger.info("[13:31:05] coins=9,999 mode=awake")
                logger.error("probe failed safely")
            finally:
                for h in list(logger.handlers):
                    logger.removeHandler(h)
                    h.close()
            frame = d.render(_snap())
            self.assertIn("hello activity", frame)
            self.assertIn("probe failed safely", frame)
            self.assertNotIn("coins=9,999", frame)
            # Historical file log still gets every line verbatim.
            text = path.read_text(encoding="utf-8")
            self.assertIn("hello activity", text)
            self.assertIn("coins=9,999", text)


class SupervisorWiringTest(unittest.TestCase):
    def _bare(self, ledger):
        from flipper.supervisor import Supervisor
        sup = Supervisor.__new__(Supervisor)
        sup.cfg = SimpleNamespace(expected_rsn="Tester",
                                  probe_expense_cap_gp=2000)
        sup.account = "default"
        sup.mode = "awake"
        sup._mapping = {4151: {"name": "Abyssal whip"}}
        sup._run_id = "run-test"
        sup._dash_cycle_count = 7
        sup._halt_new_buys = False
        sup._halt_live_input = False
        sup._breaker_reason = None
        sup._pin_halted = False
        sup._pin_fail_streak = 0
        sup.ledger = ledger
        sup._tracked_lot_basis_gp = lambda: 12345.0
        sup._held_lots = lambda: [{"qty": 1}]
        sup._equity_and_committed = lambda st, of: (100000.0, 25000.0, 999)
        sup._session_start = lambda: int(NOW - 60)
        sup._breaker_persisted = lambda: None
        sup._pin_locked = lambda: False
        sup._is_empty = staticmethod(
            lambda o: not o or (isinstance(o, dict)
                                and o.get("state") == "EMPTY"))
        return sup

    def test_dash_update_snapshot(self):
        captured = {}

        class FakeDash:
            start_ts = float(START)

            def update(self, snap):
                captured.update(snap)

        def get_plan(account, slot, placed=None):
            return {"horizon": "patient"} if slot == 0 else None

        ledger = SimpleNamespace(
            conn=None,
            kv_get=lambda k, d=None: d,
            get_slot_plan=get_plan,
        )
        sup = self._bare(ledger)
        sup._dashboard_obj = FakeDash()
        sup._dash_update(
            state={"world": 301, "rsn": "StateName"},
            offers=[{"slot": 0, "state": "BUYING", "itemId": 4151,
                     "listedPrice": 1500, "completedQuantity": 1,
                     "totalQuantity": 4, "placedAt": 111},
                    {"slot": 1, "state": "EMPTY"}],
            coins=50000, phase="cycle")
        self.assertEqual(captured["rsn"], "Tester")
        self.assertEqual(captured["world"], 301)
        self.assertEqual(captured["status"], "RUNNING")
        self.assertEqual(captured["exposure_pct"], 25.0)
        self.assertEqual(captured["held_basis_gp"], 12345.0)
        self.assertEqual(captured["held_stacks"], 1)
        self.assertEqual(captured["probe_cap"], 2000)
        self.assertEqual(captured["cycle_count"], 7)
        self.assertEqual(captured["slots"][0]["item"], "Abyssal whip")
        self.assertEqual(captured["slots"][0]["horizon"], "patient")
        self.assertEqual(captured["slots"][0]["done"], 1)
        self.assertEqual(captured["slots"][1]["state"], "EMPTY")
        self.assertEqual(captured["slots"][2]["state"], "EMPTY")

    def test_dash_update_noop_without_dashboard(self):
        sup = self._bare(SimpleNamespace(conn=None))
        sup._dashboard_obj = None
        sup._dash_update(state={"world": 301})  # must not raise

    def test_env_disable_keeps_console_handler(self):
        from flipper.supervisor import Supervisor
        sup = Supervisor.__new__(Supervisor)
        logger = logging.getLogger("flipper-test-dash-env-off")
        logger.handlers = []
        console = logging.StreamHandler(io.StringIO())
        logger.addHandler(console)
        sup._logger_obj = logger
        sup._dashboard_obj = None
        sup._run_id = "run-test"
        with mock.patch.dict(os.environ, {"FLIPPER_DASHBOARD": "0"}):
            sup._maybe_start_dashboard()
        self.assertIsNone(sup._dashboard_obj)
        self.assertIn(console, logger.handlers)
        logger.removeHandler(console)

    def test_env_enable_swaps_handler_and_restores_stdout(self):
        saved = sys.stdout
        from flipper.supervisor import Supervisor
        sup = Supervisor.__new__(Supervisor)
        logger = logging.getLogger("flipper-test-dash-env-on")
        logger.handlers = []
        logger.propagate = False
        with tempfile.TemporaryDirectory() as td:
            fh = logging.handlers.RotatingFileHandler(
                Path(td) / "run.log", maxBytes=100000, backupCount=1,
                encoding="utf-8")
            console = logging.StreamHandler(io.StringIO())
            logger.addHandler(fh)
            logger.addHandler(console)
            sup._logger_obj = logger
            sup._dashboard_obj = None
            sup._run_id = "run-test"
            sup._ledger_closed = True
            try:
                with mock.patch.dict(os.environ,
                                     {"FLIPPER_DASHBOARD": "1"}):
                    sup._maybe_start_dashboard()
                self.assertIsNotNone(sup._dashboard_obj)
                self.assertNotIn(console, logger.handlers)
                self.assertIn(fh, logger.handlers)
                self.assertTrue(any(
                    isinstance(h, DashboardLogHandler)
                    for h in logger.handlers))
                self.assertIsNot(sys.stdout, saved)
            finally:
                try:
                    sup.close()
                except Exception:
                    pass
                if sys.stdout is not saved:
                    sys.stdout = saved
                for h in list(logger.handlers):
                    logger.removeHandler(h)
                    h.close()
            self.assertIs(sys.stdout, saved)


if __name__ == "__main__":
    unittest.main()
