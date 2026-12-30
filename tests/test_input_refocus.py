"""AttachThreadInput refocus tests (fakes only, zero real Win32 focus calls).

Run: flipper\\.venv\\Scripts\\python.exe -m unittest tests.test_input_refocus -v
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flipper.input_controller import InputController

HWND = 12345
OTHER = 99999
CUR_TID = 100
FG_TID = 200
TARGET_TID = 300


class FakeUser32:
    pass


class RefocusFake:
    """Stateful fake ``_call``: foreground flips to target only when
    SetForegroundWindow is called while attached."""

    def __init__(self, *, foreground=OTHER, raise_on_attached_setfg=False,
                 cur_tid=CUR_TID, fg_tid=FG_TID, target_tid=TARGET_TID):
        self.foreground = foreground
        self.calls = []  # (name, args)
        self.attached = set()
        self.raise_on_attached_setfg = raise_on_attached_setfg
        self.cur_tid = cur_tid
        self.tids = {OTHER: fg_tid, HWND: target_tid}

    def __call__(self, name, *args):
        self.calls.append((name, args))
        if name == "GetForegroundWindow":
            return self.foreground
        if name == "IsWindow":
            return 1
        if name == "IsIconic":
            return 0
        if name == "GetWindowThreadProcessId":
            return self.tids.get(args[0], 0)
        if name == "AttachThreadInput":
            _cur, t_id, attach = args
            if attach:
                self.attached.add(t_id)
            else:
                self.attached.discard(t_id)
            return 1
        if name == "SetForegroundWindow":
            if self.raise_on_attached_setfg and self.attached:
                raise RuntimeError("fake SetForegroundWindow failure")
            if self.attached:
                self.foreground = HWND
            return 1
        if name in ("BringWindowToTop", "SetActiveWindow"):
            return 1
        return None

    def attach_calls(self, flag):
        return [a for n, a in self.calls
                if n == "AttachThreadInput" and a[2] is flag]

    def count(self, name, flag=None):
        return sum(1 for n, a in self.calls
                   if n == name and (flag is None or a[2] is flag))


def make_ctl(fake, *, dry_run=False, rect=(0, 0, 800, 600), iconic=False,
             expected_size=None):
    tmp = tempfile.mkdtemp(prefix="flipper_refocus_test_")
    ctl = InputController(dry_run=dry_run, halt_file=False,
                          user32=FakeUser32(), _platform="win32")
    ctl.target_hwnd = HWND
    ctl.expected_size = expected_size
    ctl._call = fake  # instance-level fake; zero real Win32 calls
    ctl._current_thread_id = lambda: fake.cur_tid
    ctl._current_rect = lambda: rect
    ctl._is_iconic = lambda: iconic
    ctl._is_window = lambda: True
    return ctl


class TestAttachRefocus(unittest.TestCase):
    def test_attach_refocus_succeeds_and_detaches_all(self):
        fake = RefocusFake()
        ctl = make_ctl(fake)
        self.assertTrue(ctl.verify_foreground())
        self.assertEqual(fake.foreground, HWND)
        attaches = fake.attach_calls(True)
        detaches = fake.attach_calls(False)
        self.assertEqual(len(attaches), 2)  # fg tid + target tid
        self.assertEqual(len(detaches), len(attaches))
        self.assertEqual({a[1] for a in detaches}, {FG_TID, TARGET_TID})
        self.assertEqual(fake.attached, set())

    def test_setfg_raises_still_detaches_and_fails_closed(self):
        fake = RefocusFake(raise_on_attached_setfg=True)
        ctl = make_ctl(fake)
        with self.assertRaises(RuntimeError):
            ctl.verify_foreground()
        self.assertEqual(len(fake.attach_calls(True)), 2)
        self.assertEqual(len(fake.attach_calls(False)), 2)
        self.assertEqual(fake.attached, set())

    def test_no_refocus_when_attempt_false(self):
        fake = RefocusFake()
        ctl = make_ctl(fake)
        with self.assertRaises(RuntimeError):
            ctl.verify_foreground(attempt_refocus=False)
        self.assertEqual(fake.count("SetForegroundWindow"), 0)
        self.assertEqual(fake.count("AttachThreadInput"), 0)

    def test_dry_run_no_focus_calls(self):
        fake = RefocusFake()
        ctl = make_ctl(fake, dry_run=True)
        self.assertTrue(ctl.verify_foreground())
        self.assertEqual(fake.calls, [])

    def test_minimized_refuses_before_attach(self):
        fake = RefocusFake()
        ctl = make_ctl(fake, iconic=True)
        with self.assertRaises(RuntimeError):
            ctl.verify_foreground()
        self.assertEqual(fake.count("AttachThreadInput"), 0)
        self.assertEqual(fake.count("SetForegroundWindow"), 0)

    def test_size_mismatch_refuses_before_attach(self):
        fake = RefocusFake()
        ctl = make_ctl(fake, rect=(0, 0, 640, 480), expected_size=(800, 600))
        with self.assertRaises(RuntimeError):
            ctl.verify_foreground()
        self.assertEqual(fake.count("AttachThreadInput"), 0)

    def test_no_self_attach_when_cur_equals_fg(self):
        fake = RefocusFake(cur_tid=FG_TID)
        ctl = make_ctl(fake)
        self.assertTrue(ctl.verify_foreground())
        attach_tids = [a[1] for a in fake.attach_calls(True)]
        self.assertNotIn(FG_TID, attach_tids)
        self.assertEqual(attach_tids, [TARGET_TID])
        self.assertEqual(len(fake.attach_calls(False)), 1)

    def test_already_foreground_no_refocus_calls(self):
        fake = RefocusFake(foreground=HWND)
        ctl = make_ctl(fake)
        self.assertTrue(ctl.verify_foreground())
        self.assertEqual(fake.count("AttachThreadInput"), 0)
        self.assertEqual(fake.count("SetForegroundWindow"), 0)


if __name__ == "__main__":
    unittest.main()
