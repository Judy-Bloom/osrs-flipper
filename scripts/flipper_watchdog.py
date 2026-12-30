#!/usr/bin/env python3
"""One-shot VM watchdog for the OSRS flipper live daemon.

Run by a Windows scheduled task (logon + periodic repeat, e.g. every
5 minutes). Each run decides, in strict order:

1. Panic latch present (``flipper/debug/panic.halt`` exists) -> no-op.
   The file is only ever existence-checked; never created, deleted or
   modified, and the latch is never cleared here.
2. A live daemon is already running -> no-op. Detected on Windows via
   the named live mutex ``Local\\osrs-flipper-live-cursor`` (see
   ``flipper.runtime.SingleInstanceLock(name="live-cursor")``) and via
   a top-level window titled ``OSRS Flipper LIVE - balanced`` (catches
   a console wrapper still starting up, before it takes the mutex).
3. Otherwise launch the operator-supplied launcher exactly once.

Exit codes: 0 = no-op / would-launch (dry-run) / launched ok;
1 = launch failed (nonzero rc, timeout, or OS error; no traceback);
2 = no launcher configured (neither ``--launcher`` nor the
``FLIPPER_LIVE_LAUNCHER`` env var).

Stdlib only. Never reads secrets (e.g. ``OSRS_GE_PIN``), never touches
the ledger / risk breaker, and never kills a process.
"""
from __future__ import annotations

import argparse
import ctypes
import errno
import os
import shlex
import subprocess
import sys
from datetime import datetime
from pathlib import Path

LIVE_MUTEX_NAME = r"Local\osrs-flipper-live-cursor"
LIVE_WINDOW_TITLE = "OSRS Flipper LIVE - balanced"
SYNCHRONIZE = 0x00100000
LAUNCH_TIMEOUT_S = 60

EXIT_OK = 0
EXIT_LAUNCH_FAILED = 1
EXIT_NO_LAUNCHER = 2


# ---------------------------------------------------------------- helpers
def is_panic_latched(path) -> bool:
    """True if the panic latch file exists. Read-only; never touches it."""
    try:
        return Path(path).exists()
    except OSError:
        return False


def mutex_is_held(mutex_name: str = LIVE_MUTEX_NAME, kernel32=None) -> bool:
    """True if the named mutex already exists (a live daemon holds it).

    ``kernel32`` may be injected (tests). Best-effort: any failure to
    open/inspect is treated as "not held" rather than crashing.
    """
    is_real = kernel32 is None
    if is_real:
        if os.name != "nt":
            return False
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        except Exception:
            return False
        try:
            kernel32.OpenMutexW.argtypes = [
                ctypes.c_ulong, ctypes.c_bool, ctypes.c_wchar_p]
            kernel32.OpenMutexW.restype = ctypes.c_void_p
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_bool
        except Exception:
            pass
    try:
        handle = kernel32.OpenMutexW(SYNCHRONIZE, False, mutex_name)
    except Exception:
        return False
    if not handle:
        return False
    try:
        kernel32.CloseHandle(handle)
    except Exception:
        pass
    return True


def titles_contain(titles, wanted: str) -> bool:
    """Pure helper: True if ``wanted`` is among the window titles."""
    return wanted in list(titles)


def window_title_exists(wanted: str = LIVE_WINDOW_TITLE, user32=None) -> bool:
    """True if any visible top-level window has exactly title ``wanted``.

    ``user32`` may be injected (tests). Best-effort: failures return
    False rather than crashing.
    """
    is_real = user32 is None
    if is_real:
        if os.name != "nt":
            return False
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
        except Exception:
            return False
    enum_windows = getattr(user32, "EnumWindows", None)
    if enum_windows is None:
        return False
    if is_real:
        try:
            win_enum_proc = ctypes.WINFUNCTYPE(
                ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
            user32.EnumWindows.argtypes = [win_enum_proc, ctypes.c_void_p]
            user32.EnumWindows.restype = ctypes.c_bool
            user32.GetWindowTextLengthW.argtypes = [ctypes.c_void_p]
            user32.GetWindowTextLengthW.restype = ctypes.c_int
            user32.GetWindowTextW.argtypes = [
                ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
            user32.GetWindowTextW.restype = ctypes.c_int
            user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
            user32.IsWindowVisible.restype = ctypes.c_bool
        except Exception:
            pass
    else:
        win_enum_proc = ctypes.WINFUNCTYPE(
            ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    found = []

    def _callback(hwnd, _lparam):
        try:
            is_visible = getattr(user32, "IsWindowVisible", None)
            if is_visible is not None and not is_visible(hwnd):
                return True
            length = int(user32.GetWindowTextLengthW(hwnd))
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            if buf.value == wanted:
                found.append(hwnd)
                return False  # stop enumerating
        except Exception:
            return True
        return True

    # Keep a reference alive for the duration of the call.
    callback = win_enum_proc(_callback)
    try:
        enum_windows(callback, 0)
    except Exception:
        return False
    return bool(found)


def _posix_lock_held(lock_path, fcntl_mod=None) -> bool:
    """Best-effort flock probe on the SingleInstanceLock lockfile."""
    if lock_path is None:
        lock_path = (Path.home() / ".cache" / "osrs-flipper"
                     / "live-live-cursor.lock")
    path = Path(lock_path)
    try:
        if not path.exists():
            return False
    except OSError:
        return False
    if fcntl_mod is None:
        try:
            import fcntl as fcntl_mod  # POSIX only
        except Exception:
            return False
    try:
        fd = os.open(str(path), os.O_RDWR)
    except OSError:
        return False
    try:
        try:
            fcntl_mod.flock(fd, fcntl_mod.LOCK_EX | fcntl_mod.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EWOULDBLOCK, errno.EAGAIN):
                return True
            return False
        # We took the lock: nobody else holds it. Release and report free.
        try:
            fcntl_mod.flock(fd, fcntl_mod.LOCK_UN)
        except Exception:
            pass
        return False
    finally:
        try:
            os.close(fd)
        except Exception:
            pass


def is_live_running(live_mutex_name: str = LIVE_MUTEX_NAME,
                    window_title: str = LIVE_WINDOW_TITLE, *,
                    kernel32=None, user32=None, lock_path=None,
                    fcntl_mod=None, platform=None) -> bool:
    """True if a live flipper daemon is already running.

    Windows: named live mutex OR a visible console window with the
    live title. Non-Windows: best-effort flock probe of the
    SingleInstanceLock lockfile. Never raises.
    """
    plat = platform or sys.platform
    try:
        if plat.startswith("win"):
            if mutex_is_held(live_mutex_name, kernel32=kernel32):
                return True
            return window_title_exists(window_title, user32=user32)
        return _posix_lock_held(lock_path, fcntl_mod=fcntl_mod)
    except Exception:
        return False


def append_log(log_path, line: str) -> bool:
    """Append one timestamped line; on failure warn on stderr, return False."""
    stamped = f"{datetime.now().astimezone().isoformat(timespec='seconds')} {line}"
    print(stamped, flush=True)
    try:
        path = Path(log_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(stamped + "\n")
        return True
    except OSError as exc:
        print(f"flipper_watchdog: cannot write log {log_path}: {exc}",
              file=sys.stderr, flush=True)
        return False


def _resolve(pathish):
    try:
        return Path(pathish).expanduser().resolve()
    except Exception:
        return Path(pathish).expanduser()


# ------------------------------------------------------------------- main
def build_parser() -> argparse.ArgumentParser:
    default_repo = _resolve(Path(__file__).resolve().parent.parent)
    parser = argparse.ArgumentParser(
        description="One-shot flipper live-daemon watchdog "
                    "(intended for a scheduled task).")
    parser.add_argument("--repo", default=str(default_repo),
                        help="repo root (default: parent of scripts/)")
    parser.add_argument("--panic-file", default=None,
                        help="panic latch path (read-only; default "
                             "<repo>/flipper/debug/panic.halt)")
    parser.add_argument("--log", default=None,
                        help="watchdog log path (default "
                             "<repo>/flipper/debug/logs/watchdog.log)")
    parser.add_argument("--launcher", default=None,
                        help="launcher script/executable that starts the "
                             "visible live console wrapper (or env "
                             "FLIPPER_LIVE_LAUNCHER)")
    parser.add_argument("--launcher-arg", action="append", default=[],
                        help="extra argument for the launcher (repeatable; "
                             "or env FLIPPER_LIVE_LAUNCHER_ARGS, "
                             "whitespace-split, when no --launcher-arg given)")
    parser.add_argument("--dry-run", action="store_true",
                        help="decide/log only; never launch")
    parser.add_argument("--once", action="store_true",
                        help="run one decision pass (the default behavior)")
    return parser


def main(argv=None, *, live_running_fn=None, runner=None) -> int:
    args = build_parser().parse_args(argv)
    repo = _resolve(args.repo)
    panic_file = (_resolve(args.panic_file) if args.panic_file
                  else repo / "flipper" / "debug" / "panic.halt")
    log_path = (_resolve(args.log) if args.log
                else repo / "flipper" / "debug" / "logs" / "watchdog.log")

    def log(line: str) -> None:
        append_log(log_path, line)

    # 1. Panic latch has absolute priority; never touch the file.
    if is_panic_latched(panic_file):
        log(f"status=panic_latch_present action=noop path={panic_file}")
        return EXIT_OK

    # 2. A live daemon already running -> no-op.
    running = (live_running_fn or is_live_running)()
    if running:
        log("status=live_running action=noop")
        return EXIT_OK

    # 3. Nothing running: need a launcher (CLI, else env).
    launcher = args.launcher or os.environ.get("FLIPPER_LIVE_LAUNCHER") or None
    if not launcher:
        log("status=no_launcher action=noop")
        return EXIT_NO_LAUNCHER

    extra_args = list(args.launcher_arg or [])
    if not extra_args:
        env_args = os.environ.get("FLIPPER_LIVE_LAUNCHER_ARGS") or ""
        if env_args.strip():
            extra_args = shlex.split(env_args)

    if args.dry_run:
        log(f"status=would_launch action=noop launcher={launcher}")
        return EXIT_OK

    launcher_path = Path(launcher)
    if launcher_path.suffix.lower() == ".py":
        cmd = [sys.executable, str(launcher_path), *extra_args]
    else:
        cmd = [str(launcher_path), *extra_args]
    run = runner or subprocess.run
    try:
        result = run(cmd, cwd=str(repo), timeout=LAUNCH_TIMEOUT_S)
    except Exception as exc:  # OSError, TimeoutExpired, ... never traceback
        log(f"status=launch_failed error={type(exc).__name__}: {exc} "
            f"launcher={launcher}")
        return EXIT_LAUNCH_FAILED
    rc = getattr(result, "returncode", None)
    if rc == 0:
        log(f"status=launched rc=0 launcher={launcher}")
        return EXIT_OK
    log(f"status=launch_failed rc={rc} launcher={launcher}")
    return EXIT_LAUNCH_FAILED


if __name__ == "__main__":
    sys.exit(main())
