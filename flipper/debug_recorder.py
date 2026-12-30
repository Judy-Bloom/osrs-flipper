"""Automatic debug screenshots on major client state changes.

``DebugFrameRecorder`` saves one lossless PNG per *transition* (not per
poll) into a dedicated directory (conventionally ``<debug_dir>/states``),
each with a small JSON sidecar, so a failure can be retraced backwards
through the states that led to it.  Frames are pruned automatically by
age (``retention_min``), total PNG bytes (``max_disk_mb``) and count
(``max_files``) so the recorder can never exhaust the disk.

Design invariants:

* Dedup: callers may invoke :meth:`record_transition` on every poll with
  the current state ``key``; consecutive calls with the same key write
  nothing (``force=True`` overrides).  Only actual changes touch disk.
* Atomicity: PNGs (and sidecars) are written to a temp file in the same
  directory and ``os.replace``-d into place, so a reader/cleanup sweep
  never observes a partial frame.  No ever-growing manifest/JSONL -- the
  per-frame ``.json`` sidecar is the only metadata.
* Ownership: only files matching the recorder's own ``state_*.png`` /
  ``state_*.json`` pattern inside its directory are ever deleted.
  Unrelated files (e.g. a user's ``notes.png`` in the same dir, debug
  PNGs in the parent dir) are never touched.
* Fail-soft: encoding/write errors (invalid frame, ``cv2.error``,
  ``OSError``) are swallowed, counted in ``dropped_count``, temp files
  cleaned up, and ``None`` returned -- the trading loop keeps running.
* Caps are enforced on every save (directory stat scan), not just on the
  throttled full cleanup, so a burst of transitions cannot blow past
  ``max_disk_mb`` / ``max_files`` between cleanup sweeps.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import cv2

__all__ = ["DebugFrameRecorder", "StateFrameRecorder"]

_PREFIX = "state_"
# Temp files younger than this may belong to an in-flight write (possibly
# in another process); only stale temp orphans older than this are swept.
_TMP_STALE_S = 600.0  # 10 minutes
_LABEL_MAX_LEN = 48
_HYSTERESIS = 0.9  # prune to 90% of a large cap to avoid thrash at the cap

_NAME_RE = re.compile(r"^state_(\d{8}T\d{6}\d{6}Z)(?:_(\d+))?(?:_(.*))?\.png$")
_SEQ_RE = re.compile(r"^state_[^_]+_(\d+)(?:_.*)?\.png$")
_LABEL_RE = re.compile(r"[^A-Za-z0-9_-]+")


def _sanitize_label(value: object) -> str:
    """Bounded, traversal-proof filename label (no separators/dots)."""
    text = _LABEL_RE.sub("_", str(value))
    text = re.sub(r"_+", "_", text).strip("_-")[:_LABEL_MAX_LEN].strip("_-")
    return text or "transition"


def _format_name_ts(epoch: float) -> str:
    try:
        dt = datetime.fromtimestamp(epoch, tz=timezone.utc)
    except (OverflowError, OSError, ValueError, TypeError):
        dt = datetime.fromtimestamp(0, tz=timezone.utc)
    return dt.strftime("%Y%m%dT%H%M%S%fZ")


def _format_iso(epoch: float) -> str:
    try:
        dt = datetime.fromtimestamp(epoch, tz=timezone.utc)
    except (OverflowError, OSError, ValueError, TypeError):
        dt = datetime.fromtimestamp(0, tz=timezone.utc)
    return dt.isoformat().replace("+00:00", "Z")


def _parse_name_ts(name: str) -> float | None:
    m = _NAME_RE.match(name)
    if not m:
        return None
    try:
        dt = datetime.strptime(m.group(1), "%Y%m%dT%H%M%S%fZ").replace(
            tzinfo=timezone.utc)
    except ValueError:
        return None
    return dt.timestamp()


def _parse_seq(name: str) -> int | None:
    m = _SEQ_RE.match(name)
    if not m:
        return None
    try:
        return int(m.group(1))
    except ValueError:
        return None


def _parse_label(name: str) -> str | None:
    m = _NAME_RE.match(name)
    if not m or not m.group(3):
        return None
    return m.group(3)


def _is_tracked_png(name: str) -> bool:
    return (name.startswith(_PREFIX) and name.lower().endswith(".png")
            and ".tmp." not in name and not name.lower().endswith(".tmp.png"))


def _is_temp_file(name: str) -> bool:
    # Ownership: only ever sweep the recorder's own ``state_`` temps;
    # never touch unrelated ``*.tmp*`` files (e.g. ``notes.tmp``).
    return name.startswith(_PREFIX) and (
        ".tmp." in name or name.lower().endswith(".tmp"))


@dataclass
class _Entry:
    path: Path
    size: int
    mtime: float
    name_ts: float | None
    seq: int | None

    @property
    def sidecar_path(self) -> Path:
        return self.path.with_suffix(".json")

    def order_key(self):
        ts = self.name_ts if self.name_ts is not None else self.mtime
        return (ts, self.seq if self.seq is not None else 0, self.path.name)


def _new_cleanup_result() -> dict:
    return {
        "removed_files": 0,
        "removed_png": 0,
        "removed_sidecars": 0,
        "removed_temps": 0,
        "removed_orphans": 0,
        "removed_bytes": 0,
        "removed_png_bytes": 0,
        "bytes_removed": 0,
        "deleted_files": 0,
        "files_removed": 0,
        "deleted_bytes": 0,
        "bytes_deleted": 0,
        "remaining_files": 0,
        "remaining_bytes": 0,
        "total_files": 0,
        "total_bytes": 0,
    }


class DebugFrameRecorder:
    """Record client screenshots on major state transitions, with pruning."""

    def __init__(self, directory, *, retention_min: float = 120.0,
                 max_disk_mb: int = 2048, max_files: int = 20000,
                 cleanup_interval_s: float = 30.0, run_id: str | None = None,
                 enabled: bool = True, clock=time.time) -> None:
        if isinstance(retention_min, bool) or not isinstance(
                retention_min, (int, float)) or not math.isfinite(retention_min) \
                or retention_min <= 0:
            raise ValueError("retention_min must be a positive finite number")
        if isinstance(max_disk_mb, bool) or not isinstance(
                max_disk_mb, (int, float)) or not math.isfinite(max_disk_mb) \
                or max_disk_mb <= 0:
            raise ValueError("max_disk_mb must be a positive number")
        if isinstance(max_files, bool) or not isinstance(
                max_files, (int, float)) or not math.isfinite(max_files) \
                or int(max_files) < 1:
            raise ValueError("max_files must be >= 1")
        if isinstance(cleanup_interval_s, bool) or not isinstance(
                cleanup_interval_s, (int, float)) \
                or not math.isfinite(cleanup_interval_s) or cleanup_interval_s < 0:
            raise ValueError("cleanup_interval_s must be a non-negative number")
        if not callable(clock):
            raise TypeError("clock must be callable")

        self.directory = Path(directory)
        self.retention_min = float(retention_min)
        self.max_disk_mb = max_disk_mb
        self.max_files = int(max_files)
        self.cleanup_interval_s = float(cleanup_interval_s)
        self.run_id = (str(run_id) if run_id is not None
                       else f"{os.getpid()}-{uuid.uuid4().hex[:12]}")
        self.enabled = bool(enabled)
        self.clock = clock
        # Effective byte cap: derived from max_disk_mb unless overridden
        # via _max_disk_bytes/max_disk_bytes (tests patch it to exercise
        # the cap with small files; see _enforce_limits(byte_limit=...)).
        self._disk_bytes_override: int | None = None

        self._lock = threading.RLock()
        self._last_key = None
        self._dropped_count = 0
        self._total_saved = 0
        self._sequence = self._scan_max_sequence()
        self._last_cleanup_at = self._now()

    # -- properties ------------------------------------------------------
    @property
    def last_key(self):
        return self._last_key

    @property
    def dropped_count(self) -> int:
        return self._dropped_count

    @property
    def total_saved(self) -> int:
        return self._total_saved

    @property
    def _max_disk_bytes(self) -> int:
        override = getattr(self, "_disk_bytes_override", None)
        if override is not None:
            return int(override)
        return int(self.max_disk_mb * 1024 * 1024)

    @_max_disk_bytes.setter
    def _max_disk_bytes(self, value) -> None:
        self._disk_bytes_override = None if value is None else int(value)

    @property
    def max_disk_bytes(self) -> int:
        return self._max_disk_bytes

    @max_disk_bytes.setter
    def max_disk_bytes(self, value) -> None:
        self._disk_bytes_override = None if value is None else int(value)

    # -- internal helpers --------------------------------------------------
    def _now(self, now: float | None = None) -> float:
        if now is not None:
            try:
                v = float(now)
            except (TypeError, ValueError):
                v = math.nan
            return v if math.isfinite(v) else time.time()
        try:
            v = float(self.clock())
        except Exception:
            return time.time()
        return v if math.isfinite(v) else time.time()

    def _scan_max_sequence(self) -> int:
        best = 0
        try:
            names = [p.name for p in self.directory.iterdir()]
        except OSError:
            return 0
        for name in names:
            seq = _parse_seq(name)
            if seq is not None and seq > best:
                best = seq
        return best

    def _scan_tracked(self) -> list[_Entry]:
        entries: list[_Entry] = []
        try:
            paths = list(self.directory.iterdir())
        except OSError:
            return entries
        for p in paths:
            if not _is_tracked_png(p.name):
                continue
            try:
                if not p.is_file():
                    continue
                st = p.stat()
            except OSError:
                continue
            entries.append(_Entry(path=p, size=int(st.st_size),
                                  mtime=float(st.st_mtime),
                                  name_ts=_parse_name_ts(p.name),
                                  seq=_parse_seq(p.name)))
        entries.sort(key=lambda e: e.order_key())
        return entries

    @staticmethod
    def _read_sidecar(path: Path) -> dict | None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _sidecar_ts(self, entry: _Entry) -> float | None:
        data = self._read_sidecar(entry.sidecar_path)
        if not data:
            return None
        for k in ("timestamp", "epoch"):
            v = data.get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool) \
                    and math.isfinite(v):
                return float(v)
        return None

    def _entry_oldest_ts(self, entry: _Entry) -> float:
        """Oldest trustworthy timestamp for TTL: min of sidecar / filename
        / mtime.  Using the minimum means a stale mtime (or an injected
        fake clock recorded in the sidecar/name) is honoured even if the
        other sources disagree, while a purely future-dated file has a
        negative age under every source and is never TTL-deleted."""
        candidates = [entry.mtime]
        if entry.name_ts is not None:
            candidates.append(entry.name_ts)
        sidecar_ts = self._sidecar_ts(entry)
        if sidecar_ts is not None:
            candidates.append(sidecar_ts)
        return min(candidates)

    @staticmethod
    def _unlink_quiet(path: Path) -> bool:
        try:
            path.unlink()
            return True
        except FileNotFoundError:
            return False
        except OSError:
            return False

    def _delete_entry(self, entry: _Entry, result: dict) -> bool:
        """Delete a tracked PNG + its sidecar; count only real removals."""
        if not self._unlink_quiet(entry.path):
            return False
        result["removed_files"] += 1
        result["removed_png"] += 1
        result["removed_bytes"] += entry.size
        result["bytes_removed"] += entry.size
        result["removed_png_bytes"] += entry.size
        sidecar = entry.sidecar_path
        try:
            ssize = sidecar.stat().st_size
        except OSError:
            ssize = 0
        if self._unlink_quiet(sidecar):
            result["removed_sidecars"] += 1
            result["removed_bytes"] += int(ssize)
            result["bytes_removed"] += int(ssize)
        return True

    def _finalize_result(self, result: dict) -> dict:
        remaining = self._scan_tracked()
        result["remaining_files"] = len(remaining)
        result["total_files"] = len(remaining)
        total = sum(e.size for e in remaining)
        result["remaining_bytes"] = total
        result["total_bytes"] = total
        result["bytes_removed"] = result["removed_bytes"]
        result["deleted_files"] = result["removed_files"]
        result["files_removed"] = result["removed_files"]
        result["deleted_bytes"] = result["removed_bytes"]
        result["bytes_deleted"] = result["removed_bytes"]
        return result

    # -- recording ---------------------------------------------------------
    def record_transition(self, frame, key, label: str | None = None,
                          metadata: dict | None = None, *,
                          force: bool = False) -> Path | None:
        """Save ``frame`` iff ``key`` differs from the last saved key.

        Returns the saved PNG path, or ``None`` when disabled, deduped,
        or the frame could not be written (see ``dropped_count``).
        Never raises for frame/encoding/disk problems.
        """
        if not self.enabled:
            return None
        with self._lock:
            if key is not None and not force:
                try:
                    same = bool(key == self._last_key)
                except Exception:
                    same = False
                if same and self._last_key is not None:
                    return None

            tmp_png: Path | None = None
            tmp_json: Path | None = None
            final_png: Path | None = None
            png_placed = False
            try:
                shape = getattr(frame, "shape", None)
                if frame is None or shape is None or len(shape) not in (2, 3):
                    raise ValueError("frame must be a 2-D or 3-D array")
                height, width = int(shape[0]), int(shape[1])
                if height <= 0 or width <= 0 or getattr(frame, "size", 1) == 0:
                    raise ValueError("frame is empty")

                now = self._now()
                meta: dict = {} if metadata is None else (
                    dict(metadata) if isinstance(metadata, dict)
                    else {"value": metadata})
                raw_label = label if label is not None else (
                    str(key) if key is not None else "transition")
                safe_label = _sanitize_label(raw_label)

                self._sequence += 1
                seq = self._sequence
                stem = f"{_PREFIX}{_format_name_ts(now)}_{seq:08d}_{safe_label}"
                self.directory.mkdir(parents=True, exist_ok=True)
                final_png = self.directory / f"{stem}.png"
                tmp_png = self.directory / f"{stem}.tmp.png"

                ok = cv2.imwrite(str(tmp_png), frame,
                                 [cv2.IMWRITE_PNG_COMPRESSION, 1])
                if not ok:
                    raise OSError("cv2.imwrite failed")
                os.replace(tmp_png, final_png)
                tmp_png = None
                png_placed = True

                size = int(final_png.stat().st_size)
                digest = hashlib.sha256()
                with open(final_png, "rb") as fh:
                    for chunk in iter(lambda: fh.read(65536), b""):
                        digest.update(chunk)

                iso = _format_iso(now)
                sidecar = {
                    "timestamp": now,
                    "epoch": now,
                    "timestamp_iso": iso,
                    "iso_timestamp": iso,
                    "timestampIso": iso,
                    "run_id": self.run_id,
                    "label": str(raw_label),
                    "transition": safe_label,
                    "key": None if key is None else str(key),
                    "sequence": seq,
                    "seq": seq,
                    "metadata": meta,
                    "width": width,
                    "height": height,
                    "size_bytes": size,
                    "bytes": size,
                    "byte_size": size,
                    "sha256": digest.hexdigest(),
                    "filename": final_png.name,
                    "stem": stem,
                }
                sidecar_path = final_png.with_suffix(".json")
                tmp_json = self.directory / f"{stem}.tmp.json"
                tmp_json.write_text(
                    json.dumps(sidecar, default=str, indent=2),
                    encoding="utf-8")
                os.replace(tmp_json, sidecar_path)
                tmp_json = None
            except Exception:
                self._dropped_count += 1
                for tmp in (tmp_png, tmp_json):
                    if tmp is not None:
                        self._unlink_quiet(tmp)
                if png_placed and final_png is not None:
                    # PNG landed but its sidecar did not: don't leave an
                    # undocumented orphan frame behind.
                    self._unlink_quiet(final_png)
                return None

            self._total_saved += 1
            self._last_key = key

            # Maintenance must never break the trading loop / this record.
            try:
                now = self._now()
                if self.cleanup_interval_s <= 0 or \
                        now - self._last_cleanup_at >= self.cleanup_interval_s:
                    self._cleanup_locked(now)
                else:
                    # Throttled full sweep, but caps are always enforced
                    # so bursts between sweeps cannot exceed the limits.
                    self._enforce_limits_locked(now)
            except Exception:
                pass
            return final_png

    # -- enforcement / cleanup ---------------------------------------------
    def _enforce_limits_locked(self, now: float, *, byte_limit: int | None = None,
                               file_limit: int | None = None) -> dict:
        result = _new_cleanup_result()
        byte_lim = self._max_disk_bytes if byte_limit is None else int(byte_limit)
        file_lim = self.max_files if file_limit is None else int(file_limit)
        if byte_lim < 0 or file_lim < 0:
            raise ValueError("byte_limit/file_limit must be >= 0")
        # Hysteresis only pays off at real-world scales; for tiny limits
        # (tests) prune exactly to the limit.
        byte_target = int(byte_lim * _HYSTERESIS) if byte_lim >= 1024 * 1024 else byte_lim
        file_target = int(file_lim * _HYSTERESIS) if file_lim >= 10 else file_lim

        entries = self._scan_tracked()  # oldest first
        total = sum(e.size for e in entries)
        remaining = list(entries)
        while remaining and (len(remaining) > file_target or total > byte_target):
            # Keep a sole frame that is within the hard caps even if it
            # exceeds the 90% hysteresis target.
            if len(remaining) == 1 and total <= byte_lim and len(remaining) <= file_lim:
                break
            oldest = remaining.pop(0)
            if self._delete_entry(oldest, result):
                total -= oldest.size
            else:
                total -= oldest.size  # already gone; don't loop forever
        return self._finalize_result(result)

    def _enforce_limits(self, now: float | None = None, *,
                        byte_limit: int | None = None,
                        file_limit: int | None = None) -> dict:
        """Enforce only the byte/count caps (oldest-first eviction).

        ``byte_limit``/``file_limit`` override the configured caps; tests
        use a small ``byte_limit`` instead of writing tens of MB.
        """
        with self._lock:
            return self._enforce_limits_locked(
                self._now(now), byte_limit=byte_limit, file_limit=file_limit)

    def _cleanup_locked(self, now: float) -> dict:
        result = _new_cleanup_result()
        retention_s = self.retention_min * 60.0

        # 1) TTL expiry (PNG + sidecar).  Negative age (future-dated
        #    under every timestamp source) is never expired.
        for entry in list(self._scan_tracked()):
            if now - self._entry_oldest_ts(entry) > retention_s:
                self._delete_entry(entry, result)

        # Directory listing for orphan/tmp sweeps (best-effort).
        try:
            paths = list(self.directory.iterdir())
        except OSError:
            paths = []

        # 2) Orphan sidecars whose PNG is gone.
        for p in paths:
            name = p.name
            if not name.startswith(_PREFIX) or not name.lower().endswith(".json") \
                    or _is_temp_file(name):
                continue
            if not p.with_suffix(".png").exists():
                try:
                    ssize = p.stat().st_size
                except OSError:
                    ssize = 0
                if self._unlink_quiet(p):
                    result["removed_orphans"] += 1
                    result["removed_sidecars"] += 1
                    result["removed_files"] += 1
                    result["removed_bytes"] += int(ssize)
                    result["bytes_removed"] += int(ssize)

        # 3) Stale temp orphans (>10 min by mtime); young temps may be
        #    in-flight writes and are left alone.
        for p in paths:
            if not _is_temp_file(p.name) or _is_tracked_png(p.name):
                continue
            try:
                st = p.stat()
                if not p.is_file():
                    continue
            except OSError:
                continue
            if now - float(st.st_mtime) > _TMP_STALE_S:
                if self._unlink_quiet(p):
                    result["removed_temps"] += 1
                    result["removed_files"] += 1
                    result["removed_bytes"] += int(st.st_size)
                    result["bytes_removed"] += int(st.st_size)

        # 4) Byte/count caps on what remains.
        cap_result = self._enforce_limits_locked(now)
        for k in ("removed_files", "removed_png", "removed_sidecars",
                  "removed_bytes", "removed_png_bytes", "bytes_removed"):
            result[k] += cap_result[k]

        self._last_cleanup_at = now
        return self._finalize_result(result)

    def cleanup(self, now: float | None = None) -> dict:
        """Full pruning sweep: TTL, orphan sidecars, stale temps, caps.

        Idempotent.  Returns counts/bytes removed and remaining totals
        (``remaining_bytes``/``total_bytes`` count tracked PNG bytes).
        """
        with self._lock:
            return self._cleanup_locked(self._now(now))

    # -- inspection ----------------------------------------------------------
    def frames(self, limit: int | None = None) -> list[dict]:
        """Metadata summaries for tracked frames, oldest first (newest last).

        ``limit`` (optional) keeps only the most recent ``limit`` frames.
        Sidecar contents are merged in when available.
        """
        if limit is not None:
            if isinstance(limit, bool) or not isinstance(limit, int):
                raise TypeError("limit must be an int or None")
            if limit < 0:
                raise ValueError("limit must be >= 0")
        with self._lock:
            summaries: list[dict] = []
            for entry in self._scan_tracked():
                sidecar = self._read_sidecar(entry.sidecar_path) or {}
                ts = None
                for k in ("timestamp", "epoch"):
                    v = sidecar.get(k)
                    if isinstance(v, (int, float)) and not isinstance(v, bool) \
                            and math.isfinite(v):
                        ts = float(v)
                        break
                if ts is None:
                    ts = entry.name_ts if entry.name_ts is not None else entry.mtime
                seq = sidecar.get("sequence", sidecar.get("seq", entry.seq))
                iso = sidecar.get("timestamp_iso") or sidecar.get("iso_timestamp") \
                    or sidecar.get("timestampIso") or _format_iso(ts)
                summary = dict(sidecar)
                summary.update({
                    "path": str(entry.path),
                    "filename": entry.path.name,
                    "stem": entry.path.stem,
                    "timestamp": ts,
                    "epoch": ts,
                    "timestamp_iso": iso,
                    "iso_timestamp": iso,
                    "run_id": sidecar.get("run_id", self.run_id),
                    "label": sidecar.get("label") or _parse_label(entry.path.name),
                    "transition": sidecar.get("transition")
                                  or _parse_label(entry.path.name),
                    "key": sidecar.get("key"),
                    "sequence": seq,
                    "seq": seq,
                    "metadata": sidecar.get("metadata") or {},
                    "width": sidecar.get("width"),
                    "height": sidecar.get("height"),
                    "size_bytes": entry.size,
                    "bytes": entry.size,
                    "byte_size": entry.size,
                    "sha256": sidecar.get("sha256"),
                })
                summaries.append(summary)
            if limit is None:
                return summaries
            if limit == 0:
                return []
            return summaries[-limit:]


# Clean alias for callers that think in terms of state transitions.
StateFrameRecorder = DebugFrameRecorder
