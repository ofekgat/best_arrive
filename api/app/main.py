"""HTTP API and static web app.

    GET  /api/health          are OSRM and OpenTripPlanner up?
    GET  /api/geocode?q=...   address and stop search
    POST /api/plan            best drop-off points for one trip
"""
from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .config import settings
from .geocode import Geocoder
from .osrm import OsrmClient, RoutingError
from .otp import Itinerary, OtpClient
from .planner import Candidate, Plan, Planner, PlanRequest
from .stops import StopIndex

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
WEB_DIR = os.environ.get("WEB_DIR", os.path.join(os.path.dirname(__file__), "..", "..", "web"))
state: dict = {}


@asynccontextmanager
async def lifespan(app: FastAPI):
    http = httpx.AsyncClient(limits=httpx.Limits(max_connections=20))
    stops = StopIndex.from_gtfs(settings.gtfs_path, settings.cache_dir)
    osrm = OsrmClient(settings.osrm_url, http)
    otp = OtpClient(settings.otp_url, http, settings.tz)
    state.update(http=http, osrm=osrm, otp=otp, stops=stops,
                 planner=Planner(stops, osrm, otp, settings),
                 geocoder=Geocoder(stops, http, settings.nominatim_url, settings.user_agent))
    yield
    await http.aclose()


app = FastAPI(title="Drop point", lifespan=lifespan)


class Place(BaseModel):
    lat: float = Field(ge=29, le=34)
    lon: float = Field(ge=34, le=36)
    label: str = ""


class PlanBody(BaseModel):
    driver_from: Place
    driver_to: Place
    passenger_to: Place
    max_detour_min: float = Field(10, ge=0, le=60)
    depart: datetime | None = None  # local time if no offset is given; now if omitted
    buffer_min: float = Field(3, ge=0, le=20)


def _r(x: float | None) -> float | None:
    return None if x is None else round(x, 1)


def _itin(it: Itinerary | None) -> dict | None:
    if it is None:
        return None
    return {
        "start": it.start.isoformat(), "end": it.end.isoformat(),
        "legs": [{
            "mode": l.mode, "route": l.route, "headsign": l.headsign,
            "from": l.from_name, "to": l.to_name, "start": l.start.isoformat(), "end": l.end.isoformat(),
            "minutes": _r(l.minutes), "stops": l.stops, "distance_m": round(l.distance_m),
            "geometry": [[round(a, 5), round(b, 5)] for a, b in l.geometry],
        } for l in it.legs],
    }


def _cand(c: Candidate, p: Plan, full: bool) -> dict:
    out = {
        "name": c.stop.label if c.stop else "היעד של הטרמפיסט",
        "stop_id": c.stop.stop_id if c.stop else None,
        "rail": bool(c.stop and c.stop.rail),
        "door": c.stop is None,
        "lat": c.point[0], "lon": c.point[1],
        "detour_min": _r(c.detour_min), "to_drop_min": _r(c.to_drop_min),
        "total_min": _r(c.total_min), "feasible": c.feasible, "status": c.status,
    }
    if full:
        out["itinerary"] = _itin(c.itinerary)
        out["route"] = [[round(a, 5), round(b, 5)] for a, b in c.route.geometry] if c.route else None
    return out


@app.get("/api/health")
async def health():
    out = {"stops": len(state["stops"].stops)}
    for name, url in (("osrm", f"{settings.osrm_url}/route/v1/driving/34.78,32.08;34.80,32.09"),
                      ("otp", f"{settings.otp_url}/otp/")):
        try:
            r = await state["http"].get(url, timeout=5)
            out[name] = r.status_code < 500
        except httpx.HTTPError:
            out[name] = False
    return out


@app.get("/api/geocode")
async def geocode(q: str = Query(min_length=2, max_length=120)):
    return await state["geocoder"].search(q)


@app.post("/api/plan")
async def plan(body: PlanBody):
    depart = body.depart or datetime.now(settings.tz)
    if depart.tzinfo is None:
        depart = depart.replace(tzinfo=settings.tz)
    req = PlanRequest((body.driver_from.lat, body.driver_from.lon), (body.driver_to.lat, body.driver_to.lon),
                      (body.passenger_to.lat, body.passenger_to.lon), body.max_detour_min, depart, body.buffer_min)
    try:
        p = await state["planner"].plan(req)
    except RoutingError as e:
        logging.getLogger(__name__).warning("%s", e)
        raise HTTPException(503, "שירות הניווט או התחבורה הציבורית לא זמין כרגע. נסו שוב בעוד רגע.") from e
    return {
        "depart": depart.isoformat(),
        "traffic_factor": p.traffic_factor,
        "driver": {"base_min": _r(p.base_min), "distance_km": _r(p.base.distance_km),
                   "route": [[round(a, 5), round(b, 5)] for a, b in p.base.geometry]},
        "transit_only": _itin(p.transit_only),
        "door": _cand(p.door, p, False) if p.door else None,
        "options": [_cand(c, p, True) for c in p.options],
        "checked": [_cand(c, p, False) for c in p.checked[:200]],
        "stats": p.stats,
    }


@app.get("/")
async def index():
    return FileResponse(os.path.join(WEB_DIR, "index.html"))


app.mount("/", StaticFiles(directory=WEB_DIR), name="web")
