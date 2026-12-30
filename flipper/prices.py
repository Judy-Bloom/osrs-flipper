"""OSRS Wiki real-time prices client (stdlib only).

Resilience/caching policy (docs/trading-strategy.md sections 1-2, review #7):

* Module-level TTL cache shared across ``PricesClient`` instances, keyed
  by ``(base, path)``: ``/mapping`` for 12h, bulk endpoints
  (``/latest``, ``/5m``, ``/1h``) and per-item ``/timeseries`` for 180s.
  This stops per-stall and
  per-cycle re-downloads of the same bulk payloads.  Only fully
  validated, converted typed results are cached (never raw payloads),
  so a malformed-but-parseable response cannot poison the cache.  Pass
  ``force=True`` to a fetch method to bypass the cache, or call
  ``clear_cache()``.
* Bounded retry (initial try + at most 2 retries) with short exponential
  backoff on timeouts/connection errors and HTTP 429/5xx only.  Other
  HTTP errors and malformed (non-dict/list, wrong-shape) responses fail
  cleanly and immediately -- never an unbounded loop.
"""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

MAPPING_TTL_S = 12 * 3600
BULK_TTL_S = 180
TIMESERIES_TTL_S = BULK_TTL_S
MAX_RETRIES = 2
RETRY_BACKOFF_S = 0.5


@dataclass
class ItemMapping:
    id: int
    name: str
    members: bool | None
    limit: int | None
    value: int | None
    icon: str | None = None  # wiki sprite filename, e.g. "Bones.png"


@dataclass
class Latest:
    high: int | None
    low: int | None
    high_time: int | None = None
    low_time: int | None = None


@dataclass
class FiveMin:
    # v2 averages are floats (<=2dp) and may be null
    avg_high: float | None
    avg_low: float | None
    high_volume: int = 0
    low_volume: int = 0
    timestamp: int | None = None  # UTC bucket start, shared by the response


# Same aggregate shape as FiveMin, from the /1h endpoint (official).
OneHour = FiveMin


@dataclass
class TimeSeriesPoint:
    """One bucket from the per-item /timeseries endpoint.

    Averages are floats (v2, <=2dp) or ints (v1) and may be null when
    no trades landed in the bucket; volumes default to 0 when absent.
    """

    timestamp: int
    avg_high_price: float | int | None
    avg_low_price: float | int | None
    high_price_volume: int = 0
    low_price_volume: int = 0


# --- shared TTL cache -------------------------------------------------------
_CACHE_LOCK = threading.Lock()
_CACHE: dict[tuple[str, str], tuple[float, object]] = {}


def _ttl_for_path(path: str) -> float:
    if path == "/mapping":
        return MAPPING_TTL_S
    if path.startswith("/timeseries"):
        return TIMESERIES_TTL_S
    return BULK_TTL_S


def _cache_get(base: str, path: str):
    with _CACHE_LOCK:
        hit = _CACHE.get((base, path))
        if hit is None:
            return None
        expires_at, raw = hit
        if time.monotonic() >= expires_at:
            del _CACHE[(base, path)]
            return None
        return raw


def _cache_put(base: str, path: str, raw) -> None:
    with _CACHE_LOCK:
        _CACHE[(base, path)] = (time.monotonic() + _ttl_for_path(path), raw)


def clear_cache() -> None:
    """Drop every cached response (all bases/paths)."""
    with _CACHE_LOCK:
        _CACHE.clear()


def _is_retryable_status(status) -> bool:
    try:
        code = int(status)
    except (TypeError, ValueError):
        return False
    return code == 429 or 500 <= code <= 599


class PricesClient:
    def __init__(self, base: str, user_agent: str, timeout: float = 15.0,
                 max_retries: int = MAX_RETRIES):
        self.base = base.rstrip("/")
        self.user_agent = user_agent
        self.timeout = timeout
        self.max_retries = max(0, int(max_retries))

    @staticmethod
    def clear_cache() -> None:
        """Clear the shared module-level response cache."""
        clear_cache()

    def _get(self, path: str, force: bool = False):
        """Fetch and JSON-decode ``path`` with bounded retry/backoff.

        Retries (up to ``max_retries`` extra attempts) only on timeout /
        connection errors and HTTP 429/5xx.  Raises ``ValueError`` for
        malformed JSON or a top-level payload that is not dict/list.

        This performs no cache reads or writes: caching is done by the
        public typed methods only after full validation/conversion, so
        malformed payloads never poison the shared cache.  ``force`` is
        accepted for backwards compatibility (stubs/callers) and ignored.
        """
        last_exc: BaseException | None = None
        for attempt in range(self.max_retries + 1):
            try:
                req = urllib.request.Request(
                    f"{self.base}{path}",
                    headers={"User-Agent": self.user_agent,
                             "Accept": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    body = resp.read()
                if isinstance(body, (bytes, bytearray)):
                    body = bytes(body).decode("utf-8")
                parsed = json.loads(body)
            except urllib.error.HTTPError as exc:
                if not _is_retryable_status(getattr(exc, "code", None)):
                    raise
                last_exc = exc
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
                last_exc = exc
            except json.JSONDecodeError as exc:
                raise ValueError(f"malformed JSON from {path}: {exc}") from exc
            else:
                if not isinstance(parsed, (dict, list)):
                    raise ValueError(
                        f"malformed response from {path}: expected JSON "
                        f"object/array, got {type(parsed).__name__}")
                return parsed
            if attempt < self.max_retries:
                time.sleep(RETRY_BACKOFF_S * (2 ** attempt))
        assert last_exc is not None  # loop only falls through after a failure
        raise last_exc

    def _fetch(self, path: str, force: bool = False):
        """Fetch raw JSON via ``_get`` (no caching here).

        Falls back to a one-argument call so test stubs replacing
        ``_get`` with ``lambda path: ...`` keep working.
        """
        try:
            return self._get(path, force=force)
        except TypeError:
            return self._get(path)  # one-arg stubbed _get

    def _typed_cache_hit(self, path: str, force: bool):
        if force:
            return None
        return _cache_get(self.base, path)

    def mapping(self, force: bool = False) -> dict[int, ItemMapping]:
        hit = self._typed_cache_hit("/mapping", force)
        if hit is not None:
            return hit
        raw = self._fetch("/mapping", force=force)
        if not isinstance(raw, list):
            raise ValueError("malformed /mapping response: expected a JSON array")
        out: dict[int, ItemMapping] = {}
        for e in raw:
            if not isinstance(e, dict) or "id" not in e:
                raise ValueError("malformed /mapping entry: missing id")
            try:
                item_id = int(e["id"])
            except (TypeError, ValueError) as exc:
                raise ValueError(f"malformed /mapping entry id: {e.get('id')!r}") from exc
            _mem = e.get("members")
            if isinstance(_mem, bool):
                _mem_val = _mem
            elif isinstance(_mem, int) and _mem in (0, 1):
                _mem_val = bool(_mem)
            else:
                _mem_val = None  # unknown membership must fail closed for buys
            out[item_id] = ItemMapping(
                id=item_id, name=str(e.get("name", "?")),
                members=_mem_val, limit=e.get("limit"), value=e.get("value"),
                icon=e.get("icon"),
            )
        _cache_put(self.base, "/mapping", out)
        return out

    def latest(self, force: bool = False) -> dict[int, Latest]:
        hit = self._typed_cache_hit("/latest", force)
        if hit is not None:
            return hit
        raw = self._fetch("/latest", force=force)
        data = _data_dict(raw, "/latest")
        out: dict[int, Latest] = {}
        for k, v in data.items():
            if not isinstance(v, dict):
                raise ValueError(f"malformed /latest entry for {k!r}: expected object")
            try:
                item_id = int(k)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"malformed /latest entry key: {k!r}") from exc
            out[item_id] = Latest(high=v.get("high"), low=v.get("low"),
                                  high_time=v.get("highTime"), low_time=v.get("lowTime"))
        _cache_put(self.base, "/latest", out)
        return out

    def _aggregates(self, path: str, force: bool = False) -> dict[int, FiveMin]:
        hit = self._typed_cache_hit(path, force)
        if hit is not None:
            return hit
        response = self._fetch(path, force=force)
        raw = _data_dict(response, path)
        ts = response.get("timestamp") if isinstance(response, dict) else None
        out: dict[int, FiveMin] = {}
        for k, v in raw.items():
            if not isinstance(v, dict):
                raise ValueError(f"malformed {path} entry for {k!r}: expected object")
            try:
                item_id = int(k)
                high_volume = int(v.get("highPriceVolume") or 0)
                low_volume = int(v.get("lowPriceVolume") or 0)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"malformed {path} entry for {k!r}: {exc}") from exc
            out[item_id] = FiveMin(
                avg_high=v.get("avgHighPrice"), avg_low=v.get("avgLowPrice"),
                high_volume=high_volume, low_volume=low_volume,
                timestamp=ts if type(ts) is int else None)
        _cache_put(self.base, path, out)
        return out

    def five_min(self, force: bool = False) -> dict[int, FiveMin]:
        return self._aggregates("/5m", force=force)

    def five_min_buckets(self, force: bool = False) -> list[dict[int, FiveMin]]:
        """Up to 3 newest published 5m buckets, newest-first.

        Reuses the 180s bulk cache keyed by ``(base, path)`` (see
        ``_aggregates``/``_ttl_for_path``): at most 3 bulk requests per
        3 minutes total, zero per-item requests.  Older buckets are
        fetched via ``/5m?timestamp=<ts-300>`` / ``<ts-600>``.  A failing
        older bucket is skipped (buckets fetched so far are returned);
        ``PanicHalt`` always propagates.
        """
        from .input_controller import PanicHalt
        cur = self.five_min(force=force)
        if not cur:
            return []
        ts = next((m.timestamp for m in cur.values()
                   if m is not None and m.timestamp is not None), None)
        out = [cur]
        if ts is not None:
            for delta in (300, 600):
                path = f"/5m?timestamp={int(ts) - delta}"
                try:
                    fb = self._aggregates(path, force=force)
                except PanicHalt:
                    raise
                except Exception:
                    continue
                if isinstance(fb, dict) and fb:
                    out.append(fb)
        return out

    def one_hour(self, force: bool = False) -> dict[int, OneHour]:
        """Hourly aggregates — far less noisy than 12x a single /5m block."""
        return self._aggregates("/1h", force=force)

    def timeseries(self, item_id, timestep="5m", lookback="24h",
                   force: bool = False) -> list[TimeSeriesPoint]:
        """Per-item history from ``/timeseries`` (explicit call only).

        Query/response shape (verified live against the Wiki API):
        ``GET /timeseries?id=<id>&timestep=5m&lookback=24h`` returns
        ``{"data": [{"timestamp": int, "avgHighPrice": num|null,
        "avgLowPrice": num|null, "highPriceVolume": int,
        "lowPriceVolume": int}, ...], "itemId": int, ...}``.

        Version quirk: v1 accepts ``timestep`` (``5m``/``1h``/``6h``),
        but v2 (the configured base) rejects it with HTTP 400 and
        derives the step from ``lookback`` instead (``24h``->300s,
        ``7d``->3600s, ``30d``->21600s, ``1y``->86400s; its response
        carries a ``timestep`` field in seconds).  So for a ``/v2/``
        base the ``timestep`` parameter is not sent (``timestep=None``
        omits it on any base); for other bases it is sent as given.

        Results are cached per ``(base, path)`` with the 180s
        timeseries TTL, like the bulk endpoints, and only fully
        validated points are cached -- malformed top-level/entry data
        raises ``ValueError`` and never poisons the cache (a failed
        ``force=True`` refetch leaves a prior valid entry intact).
        An unknown item legitimately returns an empty list.
        """
        if isinstance(item_id, bool):
            raise ValueError(f"malformed timeseries item id: {item_id!r}")
        try:
            iid = int(item_id)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"malformed timeseries item id: {item_id!r}") from exc
        params = [("id", iid)]
        if timestep is not None:
            timestep = str(timestep).strip()
            if not timestep:
                raise ValueError("malformed timeseries timestep: empty")
            if "/v2/" not in f"{self.base}/":
                params.append(("timestep", timestep))
        if lookback is not None:
            lookback = str(lookback).strip()
            if not lookback:
                raise ValueError("malformed timeseries lookback: empty")
            params.append(("lookback", lookback))
        path = "/timeseries?" + urllib.parse.urlencode(params)

        hit = self._typed_cache_hit(path, force)
        if hit is not None:
            return hit
        raw = self._fetch(path, force=force)
        if not isinstance(raw, dict):
            raise ValueError(
                "malformed /timeseries response: expected a JSON object")
        data = raw.get("data")
        if not isinstance(data, list):
            raise ValueError(
                "malformed /timeseries response: 'data' is not a list")
        if raw.get("itemId") is not None:
            resp_id = _timeseries_int(raw.get("itemId"), "itemId")
            if resp_id != iid:
                raise ValueError(
                    f"malformed /timeseries response: itemId {resp_id} "
                    f"for requested id {iid}")
        out: list[TimeSeriesPoint] = []
        for e in data:
            if not isinstance(e, dict):
                raise ValueError(
                    "malformed /timeseries entry: expected object")
            out.append(TimeSeriesPoint(
                timestamp=_timeseries_int(e.get("timestamp"), "timestamp"),
                avg_high_price=_timeseries_price(e.get("avgHighPrice")),
                avg_low_price=_timeseries_price(e.get("avgLowPrice")),
                high_price_volume=_timeseries_volume(
                    e.get("highPriceVolume")),
                low_price_volume=_timeseries_volume(
                    e.get("lowPriceVolume")),
            ))
        _cache_put(self.base, path, out)
        return out


def _timeseries_int(value, field: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"malformed /timeseries {field}: {value!r}")
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().lstrip("+-").isdigit():
        return int(value.strip())
    raise ValueError(f"malformed /timeseries {field}: {value!r}")


def _timeseries_price(value):
    """Averages may be null; otherwise an int/float, kept as sent."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"malformed /timeseries price: {value!r}")
    return value


def _timeseries_volume(value) -> int:
    if value is None:
        return 0
    return _timeseries_int(value, "volume")


def _data_dict(raw, path: str) -> dict:
    if not isinstance(raw, dict):
        raise ValueError(f"malformed {path} response: expected a JSON object")
    data = raw.get("data", {})
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ValueError(f"malformed {path} response: 'data' is not an object")
    return data
