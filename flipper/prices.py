"""OSRS Wiki real-time prices client (stdlib only)."""
from __future__ import annotations

import json
import urllib.request
from dataclasses import dataclass


@dataclass
class ItemMapping:
    id: int
    name: str
    members: bool
    limit: int | None
    value: int | None


@dataclass
class Latest:
    high: int | None
    low: int | None
    high_time: int | None = None
    low_time: int | None = None


@dataclass
class FiveMin:
    avg_high: int | None
    avg_low: int | None
    high_volume: int = 0
    low_volume: int = 0


class PricesClient:
    def __init__(self, base: str, user_agent: str, timeout: float = 15.0):
        self.base = base.rstrip("/")
        self.user_agent = user_agent
        self.timeout = timeout

    def _get(self, path: str) -> dict:
        req = urllib.request.Request(
            f"{self.base}{path}",
            headers={"User-Agent": self.user_agent, "Accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def mapping(self) -> dict[int, ItemMapping]:
        raw = self._get("/mapping")
        out: dict[int, ItemMapping] = {}
        for e in raw:
            out[int(e["id"])] = ItemMapping(
                id=int(e["id"]), name=str(e.get("name", "?")),
                members=bool(e.get("members")), limit=e.get("limit"), value=e.get("value"),
            )
        return out

    def latest(self) -> dict[int, Latest]:
        raw = self._get("/latest").get("data", {})
        return {
            int(k): Latest(high=v.get("high"), low=v.get("low"),
                           high_time=v.get("highTime"), low_time=v.get("lowTime"))
            for k, v in raw.items()
        }

    def five_min(self) -> dict[int, FiveMin]:
        raw = self._get("/5m").get("data", {})
        return {
            int(k): FiveMin(avg_high=v.get("avgHighPrice"), avg_low=v.get("avgLowPrice"),
                            high_volume=int(v.get("highPriceVolume") or 0),
                            low_volume=int(v.get("lowPriceVolume") or 0))
            for k, v in raw.items()
        }
