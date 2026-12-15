"""The radar sites: WSR-88D (NEXRAD) and the FAA's Terminal Doppler Weather Radars.

Bundled; regenerate with scripts/build_nexrad_sites.py. TDWRs sit by big airports and
see about 90 km (417 km for their long-range reflectivity) with finer gates, so
"auto" picks the nearest WSR-88D and TDWRs are there to choose.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import cache
from importlib.resources import files

from ..hf import haversine_km

KM_PER_MI = 1.609344


@dataclass(frozen=True)
class Site:
    id: str  # ICAO, e.g. "KGSP"
    name: str
    st: str
    lat: float
    lon: float
    elev_ft: int
    kind: str = "wsr88d"  # or "tdwr"

    @property
    def tdwr(self) -> bool:
        return self.kind == "tdwr"

    @property
    def network(self) -> str:
        return "TDWR" if self.tdwr else "NEXRAD"

    @property
    def l3_id(self) -> str:
        """The three-letter id Level 3 products are filed under ("GSP" for KGSP, "CLT" for TCLT)."""
        return self.id[1:]

    @property
    def label(self) -> str:
        label = f"{self.id} {self.name}, {self.st}" if self.st else f"{self.id} {self.name}"
        return f"{label} (TDWR)" if self.tdwr else label

    def distance_km(self, lat: float, lon: float) -> float:
        return haversine_km(self.lat, self.lon, lat, lon)


@cache
def all_sites() -> tuple[Site, ...]:
    raw = json.loads((files("termwx") / "data" / "nexrad_sites.json").read_text())
    return tuple(Site(**s) for s in raw)


@cache
def _by_id() -> dict[str, Site]:
    return {s.id: s for s in all_sites()}


def get(site_id: str) -> Site | None:
    site_id = site_id.strip().upper()
    by_id = _by_id()
    if site_id in by_id:
        return by_id[site_id]
    if len(site_id) == 3:  # Level 3 style id: GSP → KGSP (or TJUA etc. for the territories)
        return next((s for s in all_sites() if s.l3_id == site_id), None)
    return None


def by_distance(lat: float, lon: float, tdwr: bool = True) -> list[tuple[Site, float]]:
    """Every site (WSR-88Ds only with tdwr=False) with its distance in km, nearest first."""
    return sorted(((s, s.distance_km(lat, lon)) for s in all_sites() if tdwr or not s.tdwr), key=lambda p: p[1])


def nearest(lat: float, lon: float) -> Site:
    """The nearest WSR-88D: what "auto" means."""
    return by_distance(lat, lon, tdwr=False)[0][0]


def resolve(setting: str, lat: float, lon: float) -> Site:
    """The configured site, or the nearest one for "auto" (or an unknown id)."""
    if setting and setting.lower() != "auto":
        site = get(setting)
        if site is not None:
            return site
    return nearest(lat, lon)
