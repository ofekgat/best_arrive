"""Client for OpenTripPlanner 2 (public transport on the GTFS schedules)."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

from .geo import Point, decode_polyline
from .osrm import RoutingError

PLAN_QUERY = """
query Plan($from: InputCoordinates!, $to: InputCoordinates!, $date: String!, $time: String!, $n: Int!) {
  plan(from: $from, to: $to, date: $date, time: $time, numItineraries: $n,
       transportModes: [{mode: WALK}, {mode: TRANSIT}]) {
    itineraries {
      startTime endTime walkDistance
      legs {
        mode startTime endTime distance headsign
        from { name lat lon }
        to { name lat lon }
        route { shortName longName }
        intermediateStops { name }
        legGeometry { points }
      }
    }
    routingErrors { code description }
  }
}
"""


@dataclass
class Leg:
    mode: str  # WALK, BUS, RAIL, TRAM, SUBWAY...
    start: datetime
    end: datetime
    from_name: str
    to_name: str
    route: str = ""
    headsign: str = ""
    stops: int = 0
    distance_m: float = 0
    geometry: list[Point] = field(default_factory=list)

    @property
    def minutes(self) -> float:
        return (self.end - self.start).total_seconds() / 60


@dataclass
class Itinerary:
    start: datetime  # when the passenger starts walking from the drop-off point
    end: datetime  # arrival at the destination
    legs: list[Leg]

    @property
    def transit_legs(self) -> list[Leg]:
        return [l for l in self.legs if l.mode != "WALK"]


_SLACK = timedelta(seconds=30)


class OtpClient:
    def __init__(self, base_url: str, client: httpx.AsyncClient, tz: ZoneInfo):
        self.url = base_url.rstrip("/") + "/otp/gtfs/v1"
        self.http = client
        self.tz = tz

    def _dt(self, ms: int) -> datetime:
        return datetime.fromtimestamp(ms / 1000, self.tz)

    async def earliest_arrival(self, origin: Point, dest: Point, depart: datetime, n: int = 3) -> Itinerary | None:
        """Best itinerary leaving origin no earlier than `depart`, or None."""
        local = depart.astimezone(self.tz)
        variables = {
            "from": {"lat": origin[0], "lon": origin[1]},
            "to": {"lat": dest[0], "lon": dest[1]},
            "date": local.strftime("%Y-%m-%d"),
            "time": local.strftime("%H:%M:%S"),
            "n": n,
        }
        try:
            r = await self.http.post(self.url, json={"query": PLAN_QUERY, "variables": variables}, timeout=30)
        except httpx.HTTPError as e:
            raise RoutingError(f"OpenTripPlanner unreachable: {e}") from e
        if r.status_code != 200:
            raise RoutingError(f"OpenTripPlanner {r.status_code}: {r.text[:200]}")
        body = r.json()
        if body.get("errors"):
            raise RoutingError(f"OpenTripPlanner: {body['errors'][0].get('message')}")
        its = (body.get("data") or {}).get("plan", {}).get("itineraries") or []
        best = None
        for it in its:
            legs = [Leg(
                mode=l["mode"],
                start=self._dt(l["startTime"]),
                end=self._dt(l["endTime"]),
                from_name=l["from"]["name"],
                to_name=l["to"]["name"],
                route=((l.get("route") or {}).get("shortName") or (l.get("route") or {}).get("longName") or ""),
                headsign=l.get("headsign") or "",
                stops=len(l.get("intermediateStops") or []) + (1 if l["mode"] != "WALK" else 0),
                distance_m=l.get("distance") or 0,
                geometry=decode_polyline((l.get("legGeometry") or {}).get("points") or ""),
            ) for l in it["legs"]]
            cand = Itinerary(self._dt(it["startTime"]), self._dt(it["endTime"]), legs)
            if cand.start < local.replace(microsecond=0) - _SLACK:
                continue  # OTP sometimes returns options that leave earlier
            if best is None or cand.end < best.end:
                best = cand
        return best

