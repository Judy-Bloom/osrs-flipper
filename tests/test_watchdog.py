"""Offline tests for scripts/flipper_watchdog.py.

All paths are temp dirs; the real panic.halt / log are never touched.
The real live mutex/window are only probed read-only in one sanity test.
"""
import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "flipper_watchdog", REPO / "scripts" / "flipper_watchdog.py")
wd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wd)


def _write_launcher(dirpath: Path, exit_code: int = 0) -> Path:
    script = dirpath / "launcher.py"
    script.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "Path(sys.argv[1]).write_text('launched', encoding='utf-8')\n"
        f"raise SystemExit({exit_code})\n",
        encoding="utf-8")
    return script


class _WatchdogBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.panic = self.dir / "panic.halt"
        self.log = self.dir / "logs" / "watchdog.log"
        self.marker = self.dir / "marker.txt"
        self.launcher = _write_launcher(self.dir)
        self._saved_env = {k: os.environ.get(k) for k in
                           ("FLIPPER_LIVE_LAUNCHER",
                            "FLIPPER_LIVE_LAUNCHER_ARGS")}
        for k in self._saved_env:
            os.environ.pop(k, None)
        self.addCleanup(self._restore_env)
        self.live_calls = []

    def _restore_env(self):
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _no_live(self):
        def _fn():
            self.live_calls.append(1)
            return False
        return _fn

    def _argv(self, *extra):
        return ["--repo", str(self.dir), "--panic-file", str(self.panic),
                "--log", str(self.log), *extra]

    def _log_text(self):
        return self.log.read_text(encoding="utf-8") if self.log.exists() else ""


class TestDecisions(_WatchdogBase):
    def test_panic_present_noop_file_untouched(self):
        self.panic.write_text("latched\n", encoding="utf-8")
        rc = wd.main(self._argv("--launcher", str(self.launcher),
                                "--launcher-arg", str(self.marker)),
                     live_running_fn=self._no_live())
        self.assertEqual(rc, 0)
        self.assertFalse(self.marker.exists())
        self.assertIn("status=panic_latch_present action=noop", self._log_text())
        self.assertEqual(self.panic.read_text(encoding="utf-8"), "latched\n")

    def test_panic_priority_over_live_and_missing_launcher(self):
        self.panic.write_text("x", encoding="utf-8")

        def _live():
            self.live_calls.append(1)
            return True

        rc = wd.main(self._argv(), live_running_fn=_live)  # no launcher at all
        self.assertEqual(rc, 0)
        self.assertEqual(self.live_calls, [])  # panic short-circuits first
        self.assertIn("panic_latch_present", self._log_text())

    def test_panic_in_dry_run_same_noop(self):
        self.panic.write_text("x", encoding="utf-8")
        rc = wd.main(self._argv("--dry-run", "--launcher", str(self.launcher)),
                     live_running_fn=self._no_live())
        self.assertEqual(rc, 0)
        self.assertIn("panic_latch_present", self._log_text())
        self.assertFalse(self.marker.exists())

    def test_live_running_noop(self):
        rc = wd.main(self._argv("--launcher", str(self.launcher),
                                "--launcher-arg", str(self.marker)),
                     live_running_fn=lambda: True)
        self.assertEqual(rc, 0)
        self.assertFalse(self.marker.exists())
        self.assertIn("status=live_running action=noop", self._log_text())

    def test_launches_py_launcher_once(self):
        rc = wd.main(self._argv("--launcher", str(self.launcher),
                                "--launcher-arg", str(self.marker)),
                     live_running_fn=self._no_live())
        self.assertEqual(rc, 0)
        self.assertEqual(self.marker.read_text(encoding="utf-8"), "launched")
        self.assertIn("status=launched rc=0", self._log_text())

    def test_launches_via_env_launcher(self):
        os.environ["FLIPPER_LIVE_LAUNCHER"] = str(self.launcher)
        rc = wd.main(self._argv("--launcher-arg", str(self.marker)),
                     live_running_fn=self._no_live())
        self.assertEqual(rc, 0)
        self.assertTrue(self.marker.exists())

    def test_dry_run_would_launch_no_marker(self):
        rc = wd.main(self._argv("--dry-run", "--launcher", str(self.launcher),
                                "--launcher-arg", str(self.marker)),
                     live_running_fn=self._no_live())
        self.assertEqual(rc, 0)
        self.assertFalse(self.marker.exists())
        self.assertIn("status=would_launch", self._log_text())

    def test_missing_launcher_exit_2(self):
        rc = wd.main(self._argv(), live_running_fn=self._no_live())
        self.assertEqual(rc, 2)
        self.assertIn("status=no_launcher", self._log_text())

    def test_launch_failure_exit_7(self):
        bad = _write_launcher(self.dir, exit_code=7)
        rc = wd.main(self._argv("--launcher", str(bad),
                                "--launcher-arg", str(self.marker)),
                     live_running_fn=self._no_live())
        self.assertEqual(rc, 1)
        self.assertIn("status=launch_failed rc=7", self._log_text())
        self.assertNotIn("Traceback", self._log_text())

    def test_nonexistent_launcher_path_launch_failed(self):
        ghost = self.dir / "nope_launcher.py"
        rc = wd.main(self._argv("--launcher", str(ghost)),
                     live_running_fn=self._no_live())
        self.assertEqual(rc, 1)
        self.assertIn("status=launch_failed", self._log_text())

    def test_is_panic_latched_absent(self):
        self.assertFalse(wd.is_panic_latched(self.panic))
        self.panic.write_text("x", encoding="utf-8")
        self.assertTrue(wd.is_panic_latched(self.panic))


class FakeKernel32:
    def __init__(self, handle):
        self._handle = handle
        self.closed = []
        self.opened = []

    def OpenMutexW(self, access, inherit, name):
        self.opened.append((access, inherit, name))
        return self._handle

    def CloseHandle(self, handle):
        self.closed.append(handle)
        return True


class FakeUser32:
    def __init__(self, titles, visible=None):
        self.titles = dict(titles)          # hwnd -> title
        self.visible = dict(visible or {})  # hwnd -> bool (default True)
        self.stopped = False

    def EnumWindows(self, callback, _lparam):
        for hwnd in self.titles:
            if not callback(hwnd, 0):
                self.stopped = True
                break
        return True

    def IsWindowVisible(self, hwnd):
        return self.visible.get(hwnd, True)

    def GetWindowTextLengthW(self, hwnd):
        return len(self.titles.get(hwnd, ""))

    def GetWindowTextW(self, hwnd, buf, _n):
        buf.value = self.titles.get(hwnd, "")
        return len(buf.value)


class TestDetectionHelpers(unittest.TestCase):
    def test_mutex_present_fake_kernel32(self):
        fake = FakeKernel32(handle=4242)
        self.assertTrue(wd.mutex_is_held("Local\\test", kernel32=fake))
        self.assertEqual(fake.closed, [4242])
        self.assertEqual(fake.opened[0][2], "Local\\test")
        self.assertEqual(fake.opened[0][0], wd.SYNCHRONIZE)

    def test_mutex_absent_fake_kernel32(self):
        fake = FakeKernel32(handle=0)
        self.assertFalse(wd.mutex_is_held("Local\\test", kernel32=fake))
        self.assertEqual(fake.closed, [])

    def test_window_title_fake_user32(self):
        target = "OSRS Flipper LIVE - balanced"
        fake = FakeUser32({1: "Some other window", 2: target, 3: "later"})
        self.assertTrue(wd.window_title_exists(target, user32=fake))
        self.assertTrue(fake.stopped)  # enumeration stopped at the match

    def test_window_title_absent_and_hidden(self):
        target = "OSRS Flipper LIVE - balanced"
        fake = FakeUser32({1: "nope"})
        self.assertFalse(wd.window_title_exists(target, user32=fake))
        hidden = FakeUser32({2: target}, visible={2: False})
        self.assertFalse(wd.window_title_exists(target, user32=hidden))

    def test_titles_contain_pure(self):
        self.assertTrue(wd.titles_contain(["a", "b"], "b"))
        self.assertFalse(wd.titles_contain(["a"], "b"))

    def test_is_live_running_with_fakes(self):
        target = "OSRS Flipper LIVE - balanced"
        held = FakeKernel32(handle=9)
        self.assertTrue(wd.is_live_running(kernel32=held,
                                           user32=FakeUser32({})))
        free = FakeKernel32(handle=0)
        win = FakeUser32({5: target})
        self.assertTrue(wd.is_live_running(kernel32=free, user32=win))
        self.assertFalse(wd.is_live_running(
            kernel32=FakeKernel32(handle=0), user32=FakeUser32({1: "x"})))

    def test_posix_flock_probe_fakes(self):
        class FakeFcntl:
            LOCK_EX = 2
            LOCK_NB = 4
            LOCK_UN = 8

            def __init__(self, held):
                self._held = held

            def flock(self, fd, op):
                if self._held and op & self.LOCK_NB:
                    raise BlockingIOError("held")
                return None

        with tempfile.TemporaryDirectory() as td:
            lock = Path(td) / "live.lock"
            lock.write_text("", encoding="utf-8")
            self.assertTrue(wd.is_live_running(
                platform="linux", lock_path=lock,
                fcntl_mod=FakeFcntl(held=True)))
            self.assertFalse(wd.is_live_running(
                platform="linux", lock_path=lock,
                fcntl_mod=FakeFcntl(held=False)))
            self.assertFalse(wd.is_live_running(
                platform="linux", lock_path=Path(td) / "absent.lock",
                fcntl_mod=FakeFcntl(held=True)))

    @unittest.skipUnless(os.name == "nt", "Windows read-only sanity only")
    def test_real_is_live_running_readonly(self):
        # Read-only OpenMutexW/EnumWindows probe; either bool is fine.
        self.assertIsInstance(wd.is_live_running(), bool)


if __name__ == "__main__":
    unittest.main()
