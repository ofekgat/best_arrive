"""Choose where a driver should drop a passenger so that the passenger reaches
their destination as early as possible, without the driver's detour exceeding
what they agreed to.

    detour(c)  = drive(A→c) + drive(c→B) − drive(A→B) + stop overhead
    arrival(c) = depart + drive(A→c) + buffer + transit(c→D, leaving then)

    minimise arrival(c) over candidates c with detour(c) ≤ max_detour

Steps:
  1. OSRM gives the driver's base route A→B.
  2. GTFS stops within a corridor around it become candidates (stops.py).
  3. Two OSRM table calls give drive(A→c) and drive(c→B) for all of them, so
     every detour is exact and the infeasible ones are dropped.
  4. Feasible candidates are sent to OpenTripPlanner in order of an optimistic
     lower bound on their arrival time. Once three distinct options are known
     and the next bound cannot beat the third, the search stops.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Protocol, Sequence

from .config import Settings
from .geo import Point, haversine_km
from .osrm import Route
from .otp import Itinerary
from .stops import Stop, StopIndex


class Driving(Protocol):
    async def route(self, points: Sequence[Point]) -> Route: ...
    async def one_to_many(self, src: Point, dests: Sequence[Point]) -> list[float | None]: ...
    async def many_to_one(self, srcs: Sequence[Point], dst: Point) -> list[float | None]: ...


class Transit(Protocol):
    async def earliest_arrival(self, origin: Point, dest: Point, depart: datetime) -> Itinerary | None: ...


@dataclass
class PlanRequest:
    driver_from: Point
    driver_to: Point
    passenger_to: Point
    max_detour_min: float
    depart: datetime  # timezone-aware
    buffer_min: float = 3.0  # slack for the car arriving late at the drop-off


@dataclass
class Candidate:
    stop: Stop | None  # None = the passenger's own destination (door-to-door)
    point: Point
    to_drop_min: float  # A -> c, traffic-adjusted
    detour_min: float
    feasible: bool
    lower_bound_min: float = 0.0
    itinerary: Itinerary | None = None
    total_min: float | None = None  # depart -> arrival at D
    status: str = "over_detour"  # over_detour | pruned | no_transit | ok
    route: Route | None = None


@dataclass
class Plan:
    request: PlanRequest
    traffic_factor: float
    base: Route
    base_min: float
    options: list[Candidate]
    door: Candidate | None
    transit_only: Itinerary | None
    checked: list[Candidate]
    stats: dict = field(default_factory=dict)


def traffic_factor(t: datetime) -> float:
    """Rough multiplier on OSRM's free-flow times. Israel's work week is
    Sunday to Thursday (Python weekday 6, 0-3). A real deployment would use
    a traffic-aware engine instead."""
    wd, h = t.weekday(), t.hour + t.minute / 60
    if wd == 5:  # Saturday
        return 1.0
    if wd == 4:  # Friday
        return 1.15 if 9 <= h < 14 else 1.0
    if 6.75 <= h < 9.5:
        return 1.4
    if 15.5 <= h < 19:
        return 1.35
    if 9.5 <= h < 15.5:
        return 1.15
    return 1.05


def corridor_km(max_detour_min: float) -> float:
    """How far from the route a stop can be and still fit the detour. Leaving
    the route d km each way costs about 2d/v; at ~40 km/h, 1 km ≈ 3 min."""
    return min(8.0, max(0.5, 0.35 * max_detour_min + 0.3))


def _signature(c: Candidate) -> tuple:
    """Two drop-offs after which the passenger rides the same chain of lines
    and gets off the last one at the same stop and time are one option for
    them (typically neighbouring stops of the same bus); keep the better one."""
    legs = c.itinerary.transit_legs if c.itinerary else []
    if not legs:
        return ("direct", id(c))
    last = legs[-1]
    return (tuple(l.route for l in legs), last.to_name, last.end)


class Planner:
    def __init__(self, stops: StopIndex, driving: Driving, transit: Transit, settings: Settings):
        self.stops, self.driving, self.transit, self.s = stops, driving, transit, settings

    async def plan(self, req: PlanRequest, n_options: int = 3) -> Plan:
        t0 = time.perf_counter()
        f = traffic_factor(req.depart)
        A, B, D = req.driver_from, req.driver_to, req.passenger_to

        base_task = asyncio.create_task(self.driving.route([A, B]))
        only_task = asyncio.create_task(self.transit.earliest_arrival(A, D, req.depart))
        base = await base_task
        base_min = base.duration_min * f

        stops = self.stops.select_candidates(
            base.geometry, corridor_km(req.max_detour_min), D,
            self.s.dest_radius_m / 1000, self.s.max_candidates, exclude_near=[A])
        points = [s.point for s in stops] + [D]
        to_c, from_c = await asyncio.gather(self.driving.one_to_many(A, points),
                                            self.driving.many_to_one(points, B))
        t_osrm = time.perf_counter()

        cands: list[Candidate] = []
        for i, p in enumerate(points):
            if to_c[i] is None or from_c[i] is None:
                continue
            at_b = haversine_km(p, B) < 0.3
            det = max(0.0, (to_c[i] + from_c[i]) * f - base_min + (0 if at_b else self.s.stop_overhead_min))
            cands.append(Candidate(
                stop=stops[i] if i < len(stops) else None, point=p, to_drop_min=to_c[i] * f,
                detour_min=det, feasible=det <= req.max_detour_min + 1e-6))

        door = next((c for c in cands if c.stop is None), None)
        if door:
            door.total_min = door.to_drop_min
            door.status = "ok" if door.feasible else "over_detour"

        # Search transit from feasible stops, best lower bound first.
        todo = [c for c in cands if c.stop is not None and c.feasible]
        for c in todo:
            c.status = "pruned"
            c.lower_bound_min = (c.to_drop_min + req.buffer_min
                                 + haversine_km(c.point, D) / self.s.lb_speed_kmh * 60)
        todo.sort(key=lambda c: c.lower_bound_min)

        done: list[Candidate] = []
        if door and door.feasible:
            done.append(door)
        queries = 0
        sem = asyncio.Semaphore(self.s.transit_concurrency)

        async def run(c: Candidate):
            leave = req.depart + timedelta(minutes=c.to_drop_min + req.buffer_min)
            async with sem:
                it = await self.transit.earliest_arrival(c.point, D, leave)
            if it is None:
                c.status = "no_transit"
                return
            c.itinerary, c.status = it, "ok"
            c.total_min = (it.end - req.depart).total_seconds() / 60

        def kth_best() -> float:
            best = self._distinct(done)
            return best[n_options - 1].total_min if len(best) >= n_options else float("inf")

        i = 0
        while i < len(todo) and queries < self.s.max_transit_queries:
            bound = kth_best()
            batch = []
            while (i < len(todo) and len(batch) < self.s.transit_concurrency
                   and queries + len(batch) < self.s.max_transit_queries):
                if todo[i].lower_bound_min >= bound:
                    break
                batch.append(todo[i])
                i += 1
            if not batch:
                break
            queries += len(batch)
            await asyncio.gather(*(run(c) for c in batch))
            done.extend(c for c in batch if c.status == "ok")

        options = self._distinct(done)[:n_options]
        routes = await asyncio.gather(*(self.driving.route([A, c.point, B]) for c in options))
        for c, r in zip(options, routes):
            c.route = r
        transit_only = await only_task

        checked = sorted(cands, key=lambda c: (c.total_min is None, c.total_min or 0, c.detour_min))
        return Plan(req, f, base, base_min, options, door, transit_only, checked, {
            "candidates": len(stops),
            "feasible": sum(c.feasible for c in cands),
            "transit_queries": queries,
            "osrm_ms": round((t_osrm - t0) * 1000),
            "total_ms": round((time.perf_counter() - t0) * 1000),
        })

    @staticmethod
    def _distinct(done: list[Candidate]) -> list[Candidate]:
        best: dict[tuple, Candidate] = {}
        for c in done:
            k = _signature(c)
            if k not in best or (c.total_min, c.detour_min) < (best[k].total_min, best[k].detour_min):
                best[k] = c
        return sorted(best.values(), key=lambda c: (c.total_min, c.detour_min))
