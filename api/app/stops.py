"""GTFS stop index: where the stops are, how busy each one is and which
routes call there. Used to choose drop-off candidates along the driver's
route before any exact (and slower) routing call is made."""
from __future__ import annotations

import csv
import io
import json
import logging
import math
import os
import re
import time
import zipfile
from collections import defaultdict
from dataclasses import dataclass

from .geo import Point, densify, haversine_km

log = logging.getLogger(__name__)
CELL_DEG = 0.01  # ~1.1 km north-south, ~0.95 km east-west at Israel's latitude
RAIL = 2  # GTFS route_type for rail
CACHE_VERSION = 2


@dataclass
class Stop:
    idx: int
    stop_id: str
    name: str
    city: str
    lat: float
    lon: float
    weight: int  # scheduled stop events in the whole feed
    rail: bool
    routes: frozenset[str]

    @property
    def point(self) -> Point:
        return (self.lat, self.lon)

    @property
    def label(self) -> str:
        if self.rail or not self.city or self.city in self.name:
            return self.name
        return f"{self.name}, {self.city}"


_CITY = re.compile(r"עיר:\s*(.*?)\s*(?:רציף:|$)")


def _city(desc: str) -> str:
    m = _CITY.search(desc or "")
    return m.group(1).strip() if m else ""


def _reader(z: zipfile.ZipFile, name: str):
    return csv.DictReader(io.TextIOWrapper(z.open(name), encoding="utf-8-sig", newline=""))


def _build_stats(gtfs_path: str) -> dict:
    """One pass over stop_times.txt (~800 MB in the Israeli feed)."""
    t0 = time.time()
    with zipfile.ZipFile(gtfs_path) as z:
        route_type = {r["route_id"]: int(r["route_type"] or 3) for r in _reader(z, "routes.txt")}
        trip_route = {t["trip_id"]: t["route_id"] for t in _reader(z, "trips.txt")}
        weight: dict[str, int] = defaultdict(int)
        routes: dict[str, set[str]] = defaultdict(set)
        with z.open("stop_times.txt") as fh:
            text = io.TextIOWrapper(fh, encoding="utf-8-sig", newline="")
            header = next(csv.reader([text.readline()]))
            ti, si = header.index("trip_id"), header.index("stop_id")
            for line in text:
                parts = line.split(",", max(ti, si) + 1)
                sid = parts[si]
                weight[sid] += 1
                r = trip_route.get(parts[ti])
                if r is not None:
                    routes[sid].add(r)
    rail_stops = [s for s, rs in routes.items() if any(route_type.get(r) == RAIL for r in rs)]
    log.info("GTFS stats built in %.0fs", time.time() - t0)
    return {
        "version": CACHE_VERSION,
        "weight": weight,
        "routes": {s: sorted(rs) for s, rs in routes.items()},
        "rail": rail_stops,
    }


def _load_stats(gtfs_path: str, cache_dir: str) -> dict:
    st = os.stat(gtfs_path)
    key = f"{int(st.st_mtime)}-{st.st_size}"
    path = os.path.join(cache_dir, f"stop-stats-{key}.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if data.get("version") == CACHE_VERSION:
            return data
    data = _build_stats(gtfs_path)
    os.makedirs(cache_dir, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
    os.replace(tmp, path)
    return data


class StopIndex:
    def __init__(self, stops: list[Stop]):
        for k, s in enumerate(stops):
            s.idx = k  # positions are what the grid and corridor refer to
        self.stops = stops
        self.by_id = {s.stop_id: s for s in stops}
        self.grid: dict[tuple[int, int], list[int]] = defaultdict(list)
        for s in stops:
            self.grid[self._cell(s.lat, s.lon)].append(s.idx)

    @classmethod
    def from_gtfs(cls, gtfs_path: str, cache_dir: str) -> "StopIndex":
        stats = _load_stats(gtfs_path, cache_dir)
        weight, routes, rail = stats["weight"], stats["routes"], set(stats["rail"])
        stops: list[Stop] = []
        with zipfile.ZipFile(gtfs_path) as z:
            for r in _reader(z, "stops.txt"):
                sid = r["stop_id"]
                w = int(weight.get(sid, 0))
                if w == 0:  # stations without service, entrances, retired stops
                    continue
                stops.append(Stop(len(stops), sid, r["stop_name"].strip(), _city(r.get("stop_desc", "")),
                                  float(r["stop_lat"]), float(r["stop_lon"]), w, sid in rail,
                                  frozenset(routes.get(sid, ()))))
        log.info("Loaded %d served stops", len(stops))
        return cls(stops)

    @staticmethod
    def _cell(lat: float, lon: float) -> tuple[int, int]:
        return (math.floor(lat / CELL_DEG), math.floor(lon / CELL_DEG))

    def near(self, p: Point, radius_km: float) -> list[tuple[Stop, float]]:
        r = math.ceil(radius_km / (CELL_DEG * 95)) + 1
        ci, cj = self._cell(*p)
        out = []
        for i in range(ci - r, ci + r + 1):
            for j in range(cj - r, cj + r + 1):
                for k in self.grid.get((i, j), ()):
                    s = self.stops[k]
                    d = haversine_km(p, s.point)
                    if d <= radius_km:
                        out.append((s, d))
        out.sort(key=lambda t: t[1])
        return out

    def corridor(self, route: list[Point], radius_km: float) -> dict[int, float]:
        """Stops within radius_km of the polyline -> distance to it in km."""
        found: dict[int, float] = {}
        for p in densify(route, max(0.2, radius_km / 2)):
            for s, d in self.near(p, radius_km):
                if d < found.get(s.idx, math.inf):
                    found[s.idx] = d
        return found

    def select_candidates(self, route: list[Point], radius_km: float, dest: Point,
                          dest_radius_km: float, limit: int, exclude_near: list[Point] = ()) -> list[Stop]:
        """Pick up to `limit` drop-off candidates along the route.

        Stops are first merged into ~150 m clusters (keeping the busiest stop of
        each, since a car stops once per place). Then, in order:
          1. rail stations,
          2. stops on a route that also calls near the destination (a direct ride),
          3. the busiest remaining stops.
        """
        near_dest = self.near(dest, dest_radius_km)
        dest_routes = set().union(*(s.routes for s, _ in near_dest)) if near_dest else set()
        skip = {s.idx for p in exclude_near for s, _ in self.near(p, 0.3)}

        clusters: dict[tuple[int, int], Stop] = {}
        for idx in self.corridor(route, radius_km):
            if idx in skip:
                continue
            s = self.stops[idx]
            key = (round(s.lat / 0.0014), round(s.lon / 0.0016))
            best = clusters.get(key)
            if best is None or (s.rail, s.weight) > (best.rail, best.weight):
                clusters[key] = s

        def rank(s: Stop):
            return (not s.rail, not (s.routes & dest_routes), -s.weight)

        return sorted(clusters.values(), key=rank)[:limit]
