import asyncio
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.config import Settings
from app.geo import decode_polyline, densify, haversine_km
from app.osrm import Route
from app.otp import Itinerary, Leg
from app.planner import Planner, PlanRequest, corridor_km, traffic_factor
from app.stops import Stop, StopIndex, _city

TZ = ZoneInfo("Asia/Jerusalem")
A = (32.00, 34.80)
B = (32.80, 34.95)
D = (32.25, 35.00)
MIN_PER_KM = 1.3  # fake car speed, about 46 km/h


def stop(i, lat, lon, name, weight=100, rail=False, routes=()):
    return Stop(i, f"s{i}", name, "", lat, lon, weight, rail, frozenset(routes))


class FakeDriving:
    """Straight-line driving; `extra` adds minutes each way to reach a point
    (a stop down a side road)."""

    def __init__(self, extra=None):
        self.extra = extra or {}

    async def route(self, points):
        km = sum(haversine_km(a, b) for a, b in zip(points, points[1:]))
        return Route(km * MIN_PER_KM, km, list(points))

    async def one_to_many(self, src, dests):
        return [haversine_km(src, d) * MIN_PER_KM + self.extra.get(d, 0) for d in dests]

    async def many_to_one(self, srcs, dst):
        return [haversine_km(s, dst) * MIN_PER_KM + self.extra.get(s, 0) for s in srcs]


class FakeTransit:
    """Wait `wait` minutes, then ride at `kmh`; `fast` maps a stop point to a
    quicker line (minutes of riding) and `same_vehicle` makes stops share one bus."""

    def __init__(self, fast=None, wait=10.0, kmh=30.0, same_vehicle=()):
        self.fast, self.wait, self.kmh, self.same = fast or {}, wait, kmh, set(same_vehicle)
        self.calls = []

    async def earliest_arrival(self, origin, dest, depart):
        self.calls.append(origin)
        ride = self.fast.get(origin, haversine_km(origin, dest) / self.kmh * 60)
        board = depart + timedelta(minutes=self.wait)
        name = "shared" if origin in self.same else f"stop {origin}"
        start = datetime(2026, 12, 13, 8, 30, tzinfo=TZ) if origin in self.same else board
        leg = Leg("BUS", start, board + timedelta(minutes=ride), name, "dest", route="1")
        return Itinerary(depart, board + timedelta(minutes=ride), [leg])


def make(stops, transit, extra=None, **kw):
    s = Settings(**{"stop_overhead_min": 2.0, "transit_concurrency": 2, **kw})
    return Planner(StopIndex(stops), FakeDriving(extra), transit, s)


def req(max_detour=10, depart=datetime(2026, 12, 12, 11, 0, tzinfo=TZ)):  # Saturday: factor 1.0
    return PlanRequest(A, B, D, max_detour, depart, buffer_min=0)


def run(coro):
    return asyncio.run(coro)


def test_detour_limit_filters_candidates():
    on_route = stop(0, 32.30, 34.856, "on route")  # on the straight line A->B
    off_route = stop(1, 32.40, 34.875, "side road")
    tr = FakeTransit()
    p = run(make([on_route, off_route], tr, extra={off_route.point: 2.0}).plan(req(max_detour=5)))
    by = {c.stop.name: c for c in p.checked if c.stop}
    assert by["on route"].feasible and by["on route"].detour_min == pytest.approx(2.0, abs=0.3)
    assert not by["side road"].feasible and by["side road"].detour_min == pytest.approx(6.0, abs=0.3)
    assert off_route.point not in tr.calls


def test_best_option_is_earliest_arrival_not_smallest_detour():
    near = stop(0, 32.30, 34.856, "on route, slow bus")
    fast = stop(1, 32.20, 34.87, "small detour, express", rail=True)
    tr = FakeTransit(fast={fast.point: 3.0})
    p = run(make([near, fast], tr).plan(req(max_detour=10)))
    assert p.options[0].stop.name == "small detour, express"
    assert p.options[0].total_min < min(c.total_min for c in p.options[1:] if c.stop)


def test_door_to_door_included_only_when_detour_allows():
    s0 = stop(0, 32.30, 34.856, "on route")
    big = run(make([s0], FakeTransit()).plan(req(max_detour=60)))
    small = run(make([s0], FakeTransit()).plan(req(max_detour=3)))
    assert big.door.feasible and big.options[0].stop is None  # driving all the way wins
    assert not small.door.feasible and all(c.stop is not None for c in small.options)


def test_lower_bound_pruning_skips_hopeless_stops():
    stops = [stop(i, 32.0 + 0.04 * i, 34.80 + 0.0075 * i, f"s{i}") for i in range(1, 20)]
    tr = FakeTransit(wait=1, kmh=125)  # nearly as fast as the bound: little to prune
    slow = FakeTransit(wait=1, kmh=20)
    p1 = run(make(stops, tr, lb_speed_kmh=130).plan(req(max_detour=10)))
    p2 = run(make(stops, slow, lb_speed_kmh=130).plan(req(max_detour=10)))
    feasible = sum(1 for c in p2.checked if c.stop and c.feasible)
    assert len(p2.options) == 3
    assert len(slow.calls) < feasible  # some candidates were never queried
    assert any(c.status == "pruned" for c in p2.checked)
    # pruning never removes a better answer: compare with an exhaustive run
    full = FakeTransit(wait=1, kmh=20)
    p3 = run(make(stops, full, lb_speed_kmh=1e9).plan(req(max_detour=10)))
    name = lambda c: c.stop.name if c.stop else "door"
    assert [name(c) for c in p2.options] == [name(c) for c in p3.options]
    assert p1.options


def test_same_vehicle_counts_once():
    s1 = stop(0, 32.30, 34.856, "first")
    s2 = stop(1, 32.32, 34.86, "second")
    s3 = stop(2, 32.50, 34.90, "third")
    tr = FakeTransit(same_vehicle={s1.point, s2.point})
    p = run(make([s1, s2, s3], tr).plan(req(max_detour=10)))
    names = [c.stop.name for c in p.options if c.stop]
    assert not ({"first", "second"} <= set(names))


def test_traffic_factor_follows_israeli_week():
    assert traffic_factor(datetime(2026, 12, 13, 8, 0)) == 1.4  # Sunday morning rush
    assert traffic_factor(datetime(2026, 12, 12, 8, 0)) == 1.0  # Saturday
    assert traffic_factor(datetime(2026, 12, 11, 11, 0)) == 1.15  # Friday late morning
    assert traffic_factor(datetime(2026, 12, 10, 23, 0)) == 1.05


def test_corridor_grows_with_detour_and_is_capped():
    assert corridor_km(0) == 0.5
    assert corridor_km(10) == pytest.approx(3.8)
    assert corridor_km(60) == 8.0


def test_candidate_selection_prefers_rail_and_direct_lines():
    route = [A, B]
    rail = stop(0, 32.30, 34.856, "rail", weight=10, rail=True)
    direct = stop(1, 32.40, 34.875, "direct", weight=5, routes={"r9"})
    busy = stop(2, 32.50, 34.894, "busy", weight=9999)
    at_dest = stop(3, 32.2505, 35.0005, "at dest", routes={"r9"})
    near_a = stop(4, 32.0005, 34.8003, "near A", rail=True)
    ix = StopIndex([rail, direct, busy, at_dest, near_a])
    got = ix.select_candidates(route, 1.0, D, 0.8, 10, exclude_near=[A])
    assert [s.name for s in got] == ["rail", "direct", "busy"]


def test_geo_helpers():
    assert decode_polyline("_p~iF~ps|U_ulLnnqC_mqNvxq`@") == [(38.5, -120.2), (40.7, -120.95), (43.252, -126.453)]
    pts = densify([A, B], 1.0)
    assert all(haversine_km(p, q) <= 1.01 for p, q in zip(pts, pts[1:]))
    assert pts[0] == A and pts[-1] == B
    assert _city("רחוב: הרצל עיר: קרית עקרון רציף:  קומה: ") == "קרית עקרון"
