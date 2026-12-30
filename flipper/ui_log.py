"""Dedicated UI navigation/state-transition log.

The rotating run log stays the operator's full history; this second log is
specifically the review timeline for GE UI navigation: every detected
screen-state change plus the flow evidence around it (clicks, typed search
queries/readbacks, OCR candidates, icon-shortlist scores, gate refusals and
failure frames).  It is append-only, human-readable, thread-safe and
best-effort: any I/O error is swallowed so logging can never break a live
navigation flow.
"""
from __future__ import annotations

import os
import threading
import time
from datetime import datetime
from pathlib import Path


def ui_log_path(debug_dir) -> Path:
    """Canonical review log path inside ``<debug_dir>/logs``."""
    return Path(debug_dir) / "logs" / "ui-transitions.log"


def _one_line(value, max_len: int = 600) -> str:
    try:
        text = str(value)
    except Exception:
        text = "<unprintable>"
    text = text.replace("\r", "\\r").replace("\n", "\\n").replace("\t", " ")
    if len(text) > max_len:
        text = text[: max_len - 1] + "…"
    return text


class UILog:
    """Small append-only structured text logger for one GEClient."""

    _MAX_BYTES = 8 * 1024 * 1024

    def __init__(self, debug_dir, session_id: str | None = None,
                 max_bytes: int | None = None):
        self.path = ui_log_path(debug_dir)
        self.session = session_id or f"ui-{int(time.time())}-{os.getpid()}"
        self._lock = threading.Lock()
        self._max_bytes = int(max_bytes or self._MAX_BYTES)

    def write(self, kind: str, message: str = "", **fields) -> None:
        """Append one line: ``<iso-ts> [<session>] <KIND> <message> k=v ...``."""
        try:
            now = datetime.now().astimezone()
            stamp = now.isoformat(timespec="milliseconds")
            parts = [stamp, f"[{self.session}]", _one_line(kind, 40),
                     _one_line(message, 800)]
            for key, value in fields.items():
                if value is None:
                    continue
                parts.append(f"{key}={_one_line(value, 700)}")
            line = " ".join(p for p in parts if p != "") + "\n"
            self._rotate_if_needed(len(line))
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.path, "a", encoding="utf-8", newline="\n") as fh:
                    fh.write(line)
        except Exception:
            pass

    def _rotate_if_needed(self, incoming: int = 0) -> None:
        try:
            if not self.path.exists():
                return
            if self.path.stat().st_size + int(incoming) <= self._max_bytes:
                return
            backup = self.path.with_name(self.path.name + ".1")
            try:
                if backup.exists():
                    backup.unlink()
            except Exception:
                pass
            self.path.replace(backup)
        except Exception:
            pass
