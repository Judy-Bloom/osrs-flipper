"""Optional structured action trace ("debugger" log) for live runs.

When enabled (``cfg.action_trace_enabled`` or env ``FLIPPER_ACTION_TRACE=1``;
path override ``FLIPPER_ACTION_TRACE_PATH``), every recorded UI event,
supervisor action, and low-level input action is appended as one JSON object
per line (JSONL).  Another agent can read the file to reconstruct exactly
what the bot did and why, without scraping console logs.

Design constraints:
* Off by default; disabled calls are a cheap no-op.
* Best-effort: any error is swallowed and can never break trading.
* Thread-safe append with simple size rotation (``<path>.1``).
* JSON-safe, bounded-value serialisation (no secrets/PIN; callers never pass
  PIN digits here — input-controller trace redacts typed text when needed).
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path

_TRACE_VERSION = 1
_state_lock = threading.Lock()
_write_lock = threading.Lock()
_enabled = False
_path: Path | None = None
_run_id: str | None = None
_max_bytes = 32 * 1024 * 1024
_seq = 0
_SECRET_KEYS = ("pin", "password", "OSRS_GE_PIN")


def _truthy_env(name: str) -> bool:
    return str(os.environ.get(name, "")).strip().lower() in (
        "1", "true", "yes", "on")


def trace_path_for(debug_dir) -> Path:
    env_path = str(os.environ.get("FLIPPER_ACTION_TRACE_PATH", "")).strip()
    if env_path:
        return Path(env_path)
    return Path(debug_dir) / "logs" / "action-trace.jsonl"


def configure(cfg=None, *, debug_dir=None, run_id: str | None = None,
              path=None) -> Path | None:
    """(Re)configure the process-wide trace writer.

    Enabled when ``cfg.action_trace_enabled`` is True or env
    ``FLIPPER_ACTION_TRACE`` is truthy.  Returns the active path or None.
    """
    global _enabled, _path, _run_id, _max_bytes
    try:
        cfg_enabled = bool(getattr(cfg, "action_trace_enabled", False))
        enabled = cfg_enabled or _truthy_env("FLIPPER_ACTION_TRACE")
        base_debug = (debug_dir if debug_dir is not None
                      else getattr(cfg, "debug_dir", None))
        if path is not None:
            p = Path(path)
        elif base_debug is not None:
            p = trace_path_for(base_debug)
        else:
            p = trace_path_for(Path(__file__).resolve().parent / "debug")
        max_bytes = int(getattr(cfg, "action_trace_max_bytes",
                                32 * 1024 * 1024) or 32 * 1024 * 1024)
        with _state_lock:
            _enabled = bool(enabled)
            _path = p
            _run_id = run_id
            _max_bytes = max(4096, max_bytes)
        return p if _enabled else None
    except Exception:
        return None


def disable() -> None:
    global _enabled, _path
    with _state_lock:
        _enabled = False
        _path = None


def is_enabled() -> bool:
    return bool(_enabled)


def current_path() -> Path | None:
    return _path if _enabled else None


def _json_safe(value, depth: int = 0):
    """Bounded JSON-friendly value (never raises)."""
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return str(value)
        return value
    if isinstance(value, str):
        return value if len(value) <= 2000 else value[:1997] + "..."
    if depth >= 5:
        try:
            return str(value)[:500]
        except Exception:
            return "<unprintable>"
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        out = {}
        for k, v in list(value.items())[:120]:
            ks = str(k)
            lk = ks.lower()
            if any(s in lk for s in ("password", "ge_pin")):
                out[ks] = "<redacted>"
                continue
            if "pin" in lk and lk not in ("spinning", "mapping"):
                out[ks] = "<redacted>"
                continue
            out[ks] = _json_safe(v, depth + 1)
        return out
    if isinstance(value, (list, tuple, set, frozenset)):
        seq = list(value)
        return [_json_safe(v, depth + 1) for v in seq[:200]]
    try:
        return str(value)[:500]
    except Exception:
        return "<unprintable>"


def emit(source: str, kind: str, message: str = "",
         details: dict | None = None, **fields) -> None:
    """Append one structured trace record.  Never raises."""
    global _seq
    if not _enabled or _path is None:
        return
    try:
        now = datetime.now().astimezone()
        ts_ms = int(time.time() * 1000)
        with _state_lock:
            _seq += 1
            seq = _seq
            path = _path
            run_id = _run_id
            max_bytes = _max_bytes
        payload = {
            "v": _TRACE_VERSION,
            "ts": now.isoformat(timespec="milliseconds"),
            "ts_ms": ts_ms,
            "seq": seq,
            "pid": os.getpid(),
            "run_id": run_id,
            "source": str(source)[:40],
            "kind": str(kind)[:80],
            "message": _json_safe(str(message or "")),
        }
        det = {}
        if isinstance(details, dict):
            det.update(details)
        for k, v in (fields or {}).items():
            det[str(k)] = v
        if det:
            payload["details"] = _json_safe(det)
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        data = line.encode("utf-8")
        with _write_lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                if path.exists() and path.stat().st_size + len(data) > max_bytes:
                    backup = path.with_name(path.name + ".1")
                    try:
                        if backup.exists():
                            backup.unlink()
                    except Exception:
                        pass
                    path.replace(backup)
            except Exception:
                pass
            with open(path, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(line)
    except Exception:
        pass


def read_records(path, limit: int | None = None) -> list[dict]:
    """Read a JSONL action trace back (helper for analysis/tests)."""
    out: list[dict] = []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if isinstance(rec, dict):
                    out.append(rec)
    except Exception:
        return out
    if limit is not None and limit >= 0:
        return out[-limit:]
    return out
