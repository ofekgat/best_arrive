"""Runtime settings, read from environment variables."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo


def _f(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


@dataclass(frozen=True)
class Settings:
    osrm_url: str = os.environ.get("OSRM_URL", "http://localhost:5000")
    otp_url: str = os.environ.get("OTP_URL", "http://localhost:8080")
    gtfs_path: str = os.environ.get("GTFS_PATH", "../data/israel-gtfs.zip")
    cache_dir: str = os.environ.get("CACHE_DIR", "../data/cache")
    nominatim_url: str = os.environ.get("NOMINATIM_URL", "https://nominatim.openstreetmap.org")
    # Nominatim's usage policy asks for an identifying User-Agent.
    user_agent: str = os.environ.get("USER_AGENT", "drop-point/0.1")
    tz: ZoneInfo = field(default_factory=lambda: ZoneInfo(os.environ.get("TZ_NAME", "Asia/Jerusalem")))

    # Minutes the driver loses pulling over and back into traffic.
    stop_overhead_min: float = _f("STOP_OVERHEAD_MIN", 2.0)
    # How many stops get an exact OSRM detour check.
    max_candidates: int = int(_f("MAX_CANDIDATES", 120))
    # Hard cap on transit queries per plan.
    max_transit_queries: int = int(_f("MAX_TRANSIT_QUERIES", 40))
    transit_concurrency: int = int(_f("TRANSIT_CONCURRENCY", 6))
    # Upper bound on door-to-door transit speed, used to prune candidates
    # that cannot beat the options already found. Must not be lower than the
    # fastest real service (the Tel Aviv-Jerusalem line averages ~110 km/h).
    lb_speed_kmh: float = _f("LB_SPEED_KMH", 130.0)
    # Stops within this distance of the passenger's destination count as "near" it.
    dest_radius_m: float = _f("DEST_RADIUS_M", 800.0)


settings = Settings()
