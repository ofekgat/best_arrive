"""Address search: GTFS stop names (offline, instant) plus Nominatim.

Nominatim's public server allows at most one request per second and asks for
an identifying User-Agent; both are honoured here. For real traffic, run
your own Nominatim or use a commercial geocoder."""
from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict

import httpx

from .stops import StopIndex

log = logging.getLogger(__name__)


class Geocoder:
    def __init__(self, stops: StopIndex, client: httpx.AsyncClient, base_url: str, user_agent: str):
        self.stops, self.http, self.base, self.ua = stops, client, base_url.rstrip("/"), user_agent
        self._lock = asyncio.Lock()
        self._last = 0.0
        self._cache: OrderedDict[str, list[dict]] = OrderedDict()

    def search_stops(self, q: str, limit: int = 4) -> list[dict]:
        q = q.strip()
        if len(q) < 2:
            return []
        hits = [s for s in self.stops.stops if q in s.label]
        hits.sort(key=lambda s: (not s.rail, not s.label.startswith(q), -s.weight))
        out, seen = [], set()
        for s in hits:
            if s.label in seen:
                continue
            seen.add(s.label)
            out.append({"label": s.label, "lat": s.lat, "lon": s.lon,
                        "kind": "תחנת רכבת" if s.rail else "תחנה"})
            if len(out) == limit:
                break
        return out

    async def nominatim(self, q: str, limit: int = 5) -> list[dict]:
        key = q.strip().lower()
        if key in self._cache:
            self._cache.move_to_end(key)
            return self._cache[key]
        async with self._lock:
            wait = 1.0 - (time.monotonic() - self._last)
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                r = await self.http.get(f"{self.base}/search", timeout=10, headers={"User-Agent": self.ua}, params={
                    "q": q, "format": "jsonv2", "countrycodes": "il,ps", "accept-language": "he", "limit": limit})
                r.raise_for_status()
                rows = r.json()
            except (httpx.HTTPError, ValueError) as e:
                log.warning("Nominatim failed: %s", e)
                return []
            finally:
                self._last = time.monotonic()
        out = [{"label": row.get("display_name", "").replace(", ישראל", ""), "lat": float(row["lat"]),
                "lon": float(row["lon"]), "kind": "כתובת"} for row in rows]
        self._cache[key] = out
        if len(self._cache) > 500:
            self._cache.popitem(last=False)
        return out

    async def search(self, q: str) -> list[dict]:
        return self.search_stops(q) + await self.nominatim(q)
