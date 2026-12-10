"""Client for an OSRM server (driving times and routes)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

import httpx

from .geo import Point


class RoutingError(RuntimeError):
    pass


@dataclass
class Route:
    duration_min: float
    distance_km: float
    geometry: list[Point]


def _coords(points: Sequence[Point]) -> str:
    return ";".join(f"{lon:.6f},{lat:.6f}" for lat, lon in points)


class OsrmClient:
    def __init__(self, base_url: str, client: httpx.AsyncClient):
        self.base = base_url.rstrip("/")
        self.http = client

    async def _get(self, path: str, params: dict) -> dict:
        try:
            r = await self.http.get(f"{self.base}{path}", params=params, timeout=20)
        except httpx.HTTPError as e:
            raise RoutingError(f"OSRM unreachable: {e}") from e
        data = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        if r.status_code != 200 or data.get("code") != "Ok":
            raise RoutingError(f"OSRM {r.status_code}: {data.get('message') or data.get('code') or r.text[:200]}")
        return data

    async def route(self, points: Sequence[Point]) -> Route:
        data = await self._get(f"/route/v1/driving/{_coords(points)}",
                               {"overview": "full", "geometries": "geojson"})
        r = data["routes"][0]
        return Route(r["duration"] / 60, r["distance"] / 1000,
                     [(lat, lon) for lon, lat in r["geometry"]["coordinates"]])

    async def one_to_many(self, src: Point, dests: Sequence[Point]) -> list[float | None]:
        """Minutes from src to each destination (None where unreachable)."""
        if not dests:
            return []
        data = await self._get(f"/table/v1/driving/{_coords([src, *dests])}", {
            "sources": "0", "destinations": ";".join(str(i) for i in range(1, len(dests) + 1)),
            "annotations": "duration"})
        return [None if v is None else v / 60 for v in data["durations"][0]]

    async def many_to_one(self, srcs: Sequence[Point], dst: Point) -> list[float | None]:
        """Minutes from each source to dst (None where unreachable)."""
        if not srcs:
            return []
        n = len(srcs)
        data = await self._get(f"/table/v1/driving/{_coords([*srcs, dst])}", {
            "sources": ";".join(str(i) for i in range(n)), "destinations": str(n),
            "annotations": "duration"})
        return [None if row[0] is None else row[0] / 60 for row in data["durations"]]
