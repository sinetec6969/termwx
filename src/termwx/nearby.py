"""Warnings near you, not just over you.

NWS storm-based warnings are polygons around a storm's path, and the alerts API's
point query only returns the ones your exact point is inside. A tornado warning
a few miles away, or one that covers part of your own county, never shows up
that way. So termwx also asks for every active alert in the states around you and
keeps the short-fused storm warnings (NEARBY_EVENTS) whose polygon comes within
`nearby_mi` of you, or that name your county.
"""

from __future__ import annotations

import math
from functools import cache

from . import radar as R
from .models import Alert

NEARBY_EVENTS = frozenset({
    "Tornado Warning", "Severe Thunderstorm Warning", "Flash Flood Warning", "Extreme Wind Warning",
    "Snow Squall Warning", "Dust Storm Warning",
})
KM_PER_MI = 1.609344
EARTH_KM = 6371.0
COMPASS = ("N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW")


def compass(deg: float) -> str:
    return COMPASS[round(deg / 22.5) % 16]


def _inside(lat: float, lon: float, ring) -> bool:
    c = False
    for (y1, x1), (y2, x2) in zip(ring, [*ring[1:], ring[0]], strict=True):
        if (y1 > lat) != (y2 > lat) and lon < (x2 - x1) * (lat - y1) / (y2 - y1) + x1:
            c = not c
    return c


def distance_to(lat: float, lon: float, polygons: list[list[tuple[float, float]]]) -> tuple[float, float] | None:
    """(km, bearing in degrees) from a point to the nearest edge of these (lat, lon) rings; (0, 0) inside."""
    if not polygons:
        return None
    if any(_inside(lat, lon, ring) for ring in polygons if len(ring) >= 3):
        return 0.0, 0.0
    kx = math.cos(math.radians(lat)) * math.pi / 180 * EARTH_KM  # km per degree of longitude here
    ky = math.pi / 180 * EARTH_KM
    best: tuple[float, float, float] | None = None  # (km, dx, dy)
    for ring in polygons:
        pts = [((p[1] - lon) * kx, (p[0] - lat) * ky) for p in ring]
        for (x1, y1), (x2, y2) in zip(pts, [*pts[1:], pts[0]], strict=True):
            dx, dy = x2 - x1, y2 - y1
            t = 0.0 if dx == dy == 0 else max(0.0, min(1.0, -(x1 * dx + y1 * dy) / (dx * dx + dy * dy)))
            px, py = x1 + t * dx, y1 + t * dy
            d = math.hypot(px, py)
            if best is None or d < best[0]:
                best = (d, px, py)
    assert best is not None
    return best[0], math.degrees(math.atan2(best[1], best[2])) % 360


@cache
def _county_at(lat_k: int, lon_k: int) -> int | None:
    lat, lon = lat_k / 1000, lon_k / 1000
    rings, fips = R.load_counties(), R.load_county_fips()
    for ring, f in zip(rings, fips, strict=True):
        if not (ring[0] <= lon_k <= ring[2] and ring[1] <= lat_k <= ring[3]):
            continue
        pts = [(ring[i + 1] / 1000, ring[i] / 1000) for i in range(4, len(ring) - 1, 2)]
        if _inside(lat, lon, pts):
            return f
    return None


def home_county(lat: float, lon: float) -> int | None:
    """The FIPS code of the county a point is in (bundled outlines; None offshore or abroad)."""
    return _county_at(round(lat * 1000), round(lon * 1000))


def states_around(lat: float, lon: float, km: float) -> list[str]:
    """Postal codes of the states within `km` of a point (roughly: a box around it)."""
    dlat = km / 111.0
    dlon = km / max(1.0, 111.0 * math.cos(math.radians(lat)))
    return R.states_in_bbox(lon - dlon, lat - dlat, lon + dlon, lat + dlat)


def nearby(alerts: list[Alert], lat: float, lon: float, within_km: float) -> list[Alert]:
    """The storm warnings among `alerts` near the point, each with distance_km and bearing set."""
    county = home_county(lat, lon)
    out = []
    for a in alerts:
        if a.event not in NEARBY_EVENTS:
            continue
        where = distance_to(lat, lon, a.polygons)
        in_county = county is not None and county in a.counties
        if where is None and not in_county:
            continue
        if where is not None and where[0] > within_km and not in_county:
            continue
        a.distance_km, a.bearing = where if where is not None else (None, None)
        a.in_county = in_county
        out.append(a)
    return out
