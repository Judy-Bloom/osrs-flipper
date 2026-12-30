"""Runtime safety helpers: single-instance lock, logging, JSONL audit.

Windows uses a named mutex; POSIX uses fcntl.flock on a lockfile under
~/.cache/osrs-flipper/. Import-safe on both. Stdlib only.
"""
from __future__ import annotations

import ctypes
import errno
import json
import logging
import logging.handlers
import os
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

ERROR_ALREADY_EXISTS = 183


class AlreadyRunningError(RuntimeError):
    """Raised by SingleInstanceLock.__enter__ when the mutex is held."""


# Backwards/alternate names.
SingleInstanceError = AlreadyRunningError


class SingleInstanceLock:
    """Windows named-mutex single-instance guard.

    The mutex name is scoped (``Local\\osrs-flipper-<scope>``); pass
    ``account=`` to scope per account, or a full ``name=`` (a name already
    containing a ``\\`` namespace prefix is used verbatim).

    acquire() returns True when this process now holds the mutex and False
    when another instance already holds it. The context manager raises
    AlreadyRunningError instead of returning False. release()/close() are
    idempotent. A *kernel32* object may be injected (tests); on
    non-Windows the lock is a no-op that always acquires.
    """

    def __init__(self, name: str | None = None, account: str | None = None,
                 kernel32=None, _platform=None, _fcntl=None,
                 _lock_path=None):
        scope = account or name or "default"
        if "\\" in scope or "/" in scope:
            self.mutex_name = scope
        else:
            safe_scope = "".join(c if (c.isalnum() or c in "-_.") else "_"
                                 for c in str(scope))
            self.mutex_name = f"Local\\osrs-flipper-{safe_scope}"
        # Attributes some callers may probe.
        self.name = self.mutex_name
        self.account = account
        self._kernel32 = kernel32
        self._kernel32_is_real = kernel32 is None
        self._real_kernel32 = None
        self._handle = None
        self._acquired = False
        # POSIX seam: _platform injectable for tests on a Windows host.
        self._platform = _platform or sys.platform
        self._is_posix = not self._platform.startswith("win")
        self._fcntl = _fcntl
        self._fd = None
        if _lock_path is not None:
            self.lock_path = Path(_lock_path)
        elif str(scope) == "default":
            self.lock_path = (Path.home() / ".cache" / "osrs-flipper"
                              / "live.lock")
        else:
            safe_lock = "".join(c if (c.isalnum() or c in "-_.") else "_"
                                for c in str(scope))
            self.lock_path = (Path.home() / ".cache" / "osrs-flipper"
                              / f"live-{safe_lock}.lock")

    # -- internals ---------------------------------------------------------
    def _get_kernel32(self):
        if self._kernel32 is not None:
            return self._kernel32
        if self._real_kernel32 is not None:
            return self._real_kernel32
        try:
            self._real_kernel32 = ctypes.WinDLL(
                "kernel32", use_last_error=True)
        except Exception:
            return None
        return self._real_kernel32

    @property
    def handle(self):
        return self._handle

    @property
    def is_acquired(self) -> bool:
        return self._acquired

    locked = is_acquired

    # -- POSIX (fcntl.flock) internals ---------------------------------------
    def _get_fcntl(self):
        if self._fcntl is not None:
            return self._fcntl
        import fcntl  # POSIX only; never imported on the Windows path
        self._fcntl = fcntl
        return fcntl

    def _acquire_posix(self) -> bool:
        fcntl_mod = self._get_fcntl()
        parent = self.lock_path.parent
        try:
            parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        except TypeError:
            parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_path), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl_mod.flock(fd, fcntl_mod.LOCK_EX | fcntl_mod.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        except OSError as exc:
            os.close(fd)
            if exc.errno in (errno.EACCES, errno.EWOULDBLOCK, errno.EAGAIN):
                return False
            raise
        self._fd = fd
        self._handle = fd
        self._acquired = True
        return True

    def _release_posix(self) -> None:
        fd, self._fd = self._fd, None
        self._handle = None
        self._acquired = False
        if fd is None:
            return
        try:
            fcntl_mod = self._get_fcntl()
            try:
                fcntl_mod.flock(fd, fcntl_mod.LOCK_UN)
            except Exception:
                pass
        finally:
            try:
                os.close(fd)
            except Exception:
                pass

    # -- lifecycle ---------------------------------------------------------
    def acquire(self) -> bool:
        if self._acquired:
            return True
        if self._is_posix:
            return self._acquire_posix()
        kernel32 = self._get_kernel32()
        if kernel32 is None:
            self._acquired = True
            return True
        if self._kernel32_is_real:
            # Real WinDLL (use_last_error=True): pin HANDLE-sized
            # prototypes so a 64-bit handle is never truncated, and
            # read the captured last-error via ctypes.get_last_error().
            try:
                kernel32.CreateMutexW.argtypes = [
                    ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
                kernel32.CreateMutexW.restype = ctypes.c_void_p
            except Exception:
                pass
            try:
                kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
                kernel32.CloseHandle.restype = ctypes.c_bool
            except Exception:
                pass
        handle = kernel32.CreateMutexW(None, False, self.mutex_name)
        if not handle:
            return False
        if self._kernel32_is_real:
            try:
                err = int(ctypes.get_last_error())
            except Exception:
                err = 0
        else:
            # Injected fake kernel32 seam (tests): its GetLastError.
            try:
                err = int(kernel32.GetLastError())
            except Exception:
                try:
                    err = int(ctypes.get_last_error())
                except Exception:
                    err = 0
        if err == ERROR_ALREADY_EXISTS:
            try:
                kernel32.CloseHandle(handle)
            except Exception:
                pass
            return False
        self._handle = handle
        self._acquired = True
        return True

    def release(self) -> None:
        if self._is_posix:
            self._release_posix()
            return
        handle, self._handle = self._handle, None
        self._acquired = False
        if handle:
            kernel32 = self._get_kernel32()
            if kernel32 is not None:
                try:
                    kernel32.CloseHandle(handle)
                except Exception:
                    pass

    close = release

    def __enter__(self) -> "SingleInstanceLock":
        if not self.acquire():
            if self._is_posix:
                raise AlreadyRunningError(
                    f"another instance already holds mutex "
                    f"{self.mutex_name!r} (lockfile {self.lock_path})")
            raise AlreadyRunningError(
                f"another instance already holds mutex {self.mutex_name!r}")
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.release()
        return False


def setup_logging(log_dir, run_id: str | None = None) -> logging.Logger:
    """Return a logger with a RotatingFileHandler (+ console), timestamped.

    Idempotent for a given run_id: repeat calls reuse the same handlers.
    """
    log_dir = Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    run_id = run_id or "default"
    logger = logging.getLogger(f"flipper.{run_id}")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if any(getattr(h, "_flipper_handler", False) for h in logger.handlers):
        return logger
    fmt = logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z")
    file_handler = logging.handlers.RotatingFileHandler(
        log_dir / f"flipper-{run_id}.log", maxBytes=5 * 1024 * 1024,
        backupCount=5, encoding="utf-8")
    file_handler.setFormatter(fmt)
    file_handler._flipper_handler = True  # type: ignore[attr-defined]
    console = logging.StreamHandler()
    # Clean visible-terminal lines (no timestamp/logger noise); the
    # file handler above keeps the full ISO/level format for parsers.
    console.setFormatter(logging.Formatter("%(message)s"))
    console._flipper_handler = True  # type: ignore[attr-defined]
    logger.addHandler(file_handler)
    logger.addHandler(console)
    return logger


class AuditLogger:
    """Append-only JSONL audit log: one JSON object per line.

    Each record carries a UTC ``timestamp``, the ``run_id``, an optional
    ``event`` name, and any caller kwargs. Writes are single appends under
    a lock with flush, which is atomic enough for local append-only logs.
    """

    def __init__(self, path, run_id: str | None = None,
                 max_bytes: int = 5 * 1024 * 1024, backup_count: int = 3):
        self.path = Path(path)
        self.run_id = run_id or "default"
        self.max_bytes = int(max_bytes) if max_bytes is not None else 0
        self.backup_count = int(backup_count) if backup_count is not None else 0
        self._lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _backup_path(self, index: int) -> Path:
        return self.path.with_name(
            f"{self.path.stem}.{index}{self.path.suffix}")

    def _maybe_rotate_locked(self, incoming_bytes: int) -> None:
        """Rotate ``audit.jsonl`` -> ``audit.1.jsonl`` ... bounded."""
        if self.max_bytes <= 0:
            return
        try:
            size = self.path.stat().st_size
        except OSError:
            return
        if size == 0 or size + incoming_bytes <= self.max_bytes:
            return
        if self.backup_count <= 0:
            try:
                self.path.unlink()
            except OSError:
                pass
            return
        oldest = self._backup_path(self.backup_count)
        try:
            oldest.unlink(missing_ok=True)
        except (OSError, TypeError):
            try:
                if oldest.exists():
                    oldest.unlink()
            except OSError:
                pass
        for i in range(self.backup_count - 1, 0, -1):
            src = self._backup_path(i)
            try:
                if src.exists():
                    os.replace(src, self._backup_path(i + 1))
            except OSError:
                pass
        try:
            os.replace(self.path, self._backup_path(1))
        except OSError:
            pass

    def log(self, event: str | None = None, **kwargs) -> dict:
        record: dict = dict(kwargs)
        if event is not None:
            record["event"] = event
        record["timestamp"] = datetime.now(timezone.utc).isoformat()
        record["ts"] = record["timestamp"]
        record["run_id"] = self.run_id
        line = json.dumps(record, default=str, sort_keys=True)
        with self._lock:
            self._maybe_rotate_locked(len((line + "\n").encode("utf-8")))
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except Exception:
                    pass
        return record

    # Aliases.
    write = log
    audit = log
    record_event = log

    def close(self) -> None:
        pass

    def __enter__(self) -> "AuditLogger":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.close()
        return False
