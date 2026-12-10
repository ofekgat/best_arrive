"""Small geometry helpers. Points are (lat, lon) tuples in degrees."""
from __future__ import annotations

import math
from typing import Iterable, Sequence

Point = tuple[float, float]
EARTH_KM = 6371.0088


def haversine_km(a: Point, b: Point) -> float:
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * EARTH_KM * math.asin(math.sqrt(h))


def densify(points: Sequence[Point], step_km: float) -> list[Point]:
    """Return the polyline with extra points so that no gap exceeds step_km,
    dropping points closer than step_km/2 to the previous one."""
    if not points:
        return []
    out = [points[0]]
    for p in points[1:]:
        q = out[-1]
        d = haversine_km(q, p)
        if d < step_km / 2:
            continue
        n = max(1, math.ceil(d / step_km))
        for i in range(1, n + 1):
            t = i / n
            out.append((q[0] + (p[0] - q[0]) * t, q[1] + (p[1] - q[1]) * t))
    if out[-1] != points[-1]:
        out.append(points[-1])
    return out


def decode_polyline(s: str, precision: int = 5) -> list[Point]:
    """Decode a Google encoded polyline (used by OTP leg geometries)."""
    pts: list[Point] = []
    idx = lat = lon = 0
    factor = 10 ** precision
    while idx < len(s):
        vals = []
        for _ in range(2):
            shift = result = 0
            while True:
                b = ord(s[idx]) - 63
                idx += 1
                result |= (b & 0x1F) << shift
                shift += 5
                if b < 0x20:
                    break
            vals.append(~(result >> 1) if result & 1 else result >> 1)
        lat += vals[0]
        lon += vals[1]
        pts.append((lat / factor, lon / factor))
    return pts


def bbox(points: Iterable[Point]) -> tuple[float, float, float, float]:
    lats, lons = zip(*points)
    return min(lats), min(lons), max(lats), max(lons)
