"""Severe-weather overlays for the radar map, shared by the terminal and the web page.

- watches: NWS tornado / severe thunderstorm watch alerts, by county (their SAME codes
  matched to the bundled county outlines)
- outlook: SPC's day 1 categorical convective outlook (general thunder … high risk)
- mds: SPC mesoscale discussions in effect
- reports: local storm reports from the last few hours (tornado, hail, wind, flood)

Everything here is parsed from GeoJSON into small dataclasses; drawing lives in radar.py
(terminal) and web/radar.py + static/radar.js (browser).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime

LatLon = tuple[float, float]
Ring = list[LatLon]

# The overlay layers a person can switch on and off (config [radar] layers), in menu order.
LAYERS = {
    "warnings": "Warnings (storm-based polygons)",
    "watches": "Tornado / severe thunderstorm watches",
    "outlook": "SPC day 1 outlook",
    "mds": "SPC mesoscale discussions",
    "reports": "Storm reports, last 3 hours",
    "tfrs": "TFRs",
}
DEFAULT_LAYERS = tuple(LAYERS)

OUTLOOK_ORDER = ("TSTM", "MRGL", "SLGT", "ENH", "MDT", "HIGH")
OUTLOOK_NAMES = {"TSTM": "thunder", "MRGL": "marginal", "SLGT": "slight", "ENH": "enhanced", "MDT": "moderate",
                 "HIGH": "high"}
# SPC's own outline colors, used when a feature doesn't carry them
OUTLOOK_COLORS = {"TSTM": "#55BB55", "MRGL": "#005500", "SLGT": "#DDAA00", "ENH": "#FF6600", "MDT": "#CC0000",
                  "HIGH": "#CC00CC"}
MD_COLOR = "#0a84ff"
UNITS = {"INCH": "in", "INCHES": "in", "MPH": "mph", "KTS": "kt", "KNOTS": "kt", "F": "", "EF": ""}

# Local storm report types worth a symbol on a radar map: IEM type code → (letter, name, color)
REPORT_KINDS = {
    "T": ("T", "tornado", "#ff2d55"),
    "C": ("C", "funnel cloud", "#ff9f0a"),
    "W": ("W", "waterspout", "#ff9f0a"),
    "H": ("H", "hail", "#30d158"),
    "G": ("G", "thunderstorm wind gust", "#64d2ff"),
    "D": ("D", "thunderstorm wind damage", "#0a84ff"),
    "M": ("G", "marine thunderstorm wind", "#64d2ff"),
    "F": ("F", "flash flood", "#34c759"),
}


@dataclass
class Outlook:
    label: str  # TSTM, MRGL, SLGT, ENH, MDT, HIGH
    color: str  # outline
    fill: str
    polygons: list[Ring] = field(default_factory=list)

    @property
    def rank(self) -> int:
        return OUTLOOK_ORDER.index(self.label) if self.label in OUTLOOK_ORDER else -1

    @property
    def name(self) -> str:
        return OUTLOOK_NAMES.get(self.label, self.label.lower())


@dataclass
class Discussion:
    number: int
    concerning: str
    polygons: list[Ring] = field(default_factory=list)
    issued: datetime | None = None
    expires: datetime | None = None


@dataclass
class Report:
    kind: str  # REPORT_KINDS key
    lat: float
    lon: float
    when: datetime | None
    magnitude: str = ""  # "1.75" (in), "65" (mph), "EF2"…
    unit: str = ""
    city: str = ""
    state: str = ""
    remark: str = ""

    @property
    def letter(self) -> str:
        return REPORT_KINDS[self.kind][0]

    @property
    def color(self) -> str:
        return REPORT_KINDS[self.kind][2]

    @property
    def text(self) -> str:
        """"hail 1.75 in, 2 N Cullman AL"."""
        mag = f" {self.magnitude} {self.unit}".rstrip() if self.magnitude else ""
        where = ", ".join(x for x in (self.city, self.state) if x)
        return f"{REPORT_KINDS[self.kind][1]}{mag}" + (f", {where}" if where else "")


@dataclass
class Overlays:
    outlook: list[Outlook] = field(default_factory=list)  # lowest category first
    mds: list[Discussion] = field(default_factory=list)
    reports: list[Report] = field(default_factory=list)

    def in_view(self, bbox: tuple[float, float, float, float]) -> Overlays:
        return Overlays([o for o in self.outlook if rings_touch(o.polygons, bbox)],
                        [m for m in self.mds if rings_touch(m.polygons, bbox)],
                        [r for r in self.reports if in_bbox(r.lat, r.lon, bbox)])


def contains(rings: list[Ring], lat: float, lon: float) -> bool:
    """Is the point inside any of these (lat, lon) rings? (even–odd ray casting)"""
    for ring in rings:
        inside = False
        j = len(ring) - 1
        for i in range(len(ring)):
            (yi, xi), (yj, xj) = ring[i], ring[j]
            if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / (yj - yi) + xi:
                inside = not inside
            j = i
        if inside:
            return True
    return False


def describe(point: LatLon, overlays: Overlays | None, alerts=(), near_km: float = 8.0) -> list[str]:
    """What the overlays say about a point: watches, the outlook category, discussions, nearby reports."""
    from .radar import county_rings  # the bundled county outlines

    lat, lon = point
    out: list[str] = []
    for a in alerts:
        if getattr(a, "counties", None) and not a.polygons:
            rings = [[(r[i + 1] / 1000, r[i] / 1000) for i in range(4, len(r) - 1, 2)] for r in county_rings(a.counties)]
            if contains(rings, lat, lon):
                out.append(a.event)
    if overlays is None:
        return out
    risk = [o for o in overlays.outlook if contains(o.polygons, lat, lon)]
    if risk:
        out.append(f"SPC {risk[-1].name} risk" if risk[-1].label != "TSTM" else "SPC general thunder")
    for md in overlays.mds:
        if contains(md.polygons, lat, lon):
            out.append(f"MD {md.number}" + (f": {md.concerning.lower()}" if md.concerning else ""))
    for r in overlays.reports:
        if _km(lat, lon, r.lat, r.lon) <= near_km:
            out.append(r.text + (f" at {r.when:%H%MZ}" if r.when else ""))
    return out


def _km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 12742.0 * math.asin(min(1.0, math.sqrt(a)))


# ── parsing ────────────────────────────────────────────────────────────────
def _rings(geometry: dict | None) -> list[Ring]:
    """Outer rings of a (Multi)Polygon as (lat, lon)."""
    if not geometry:
        return []
    kind, coords = geometry.get("type"), geometry.get("coordinates") or []
    polys = [coords] if kind == "Polygon" else coords if kind == "MultiPolygon" else []
    out = []
    for poly in polys:
        if poly and len(poly[0]) >= 3:
            out.append([(float(lat), float(lon)) for lon, lat, *_ in poly[0]])
    return out


def _dt(s) -> datetime | None:
    if not isinstance(s, str) or not s:
        return None
    try:
        return datetime.fromisoformat(s)  # 3.11+ reads a trailing Z
    except ValueError:
        return None


def parse_outlook(data: dict) -> list[Outlook]:
    out = []
    for f in (data or {}).get("features") or []:
        p = f.get("properties") or {}
        label = str(p.get("LABEL") or "").upper()
        rings = _rings(f.get("geometry"))
        if label in OUTLOOK_ORDER and rings:
            out.append(Outlook(label, p.get("stroke") or OUTLOOK_COLORS[label], p.get("fill") or OUTLOOK_COLORS[label],
                               rings))
    return sorted(out, key=lambda o: o.rank)


def parse_mds(data: dict) -> list[Discussion]:
    out = []
    for f in (data or {}).get("features") or []:
        p = f.get("properties") or {}
        rings = _rings(f.get("geometry"))
        if rings:
            out.append(Discussion(int(p.get("num") or 0), str(p.get("concerning") or "").strip(), rings,
                                  _dt(p.get("issue")), _dt(p.get("expire"))))
    return out


_DIRS = {"N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"}


def _city(s) -> str:
    """"2 NNW LONE STAR" → "2 NNW Lone Star": IEM's cities are upper case."""
    words = str(s or "").split()
    return " ".join(w if w in _DIRS or w[0].isdigit() else w.capitalize() for w in words)


def parse_reports(data: dict) -> list[Report]:
    out = []
    for f in (data or {}).get("features") or []:
        p = f.get("properties") or {}
        kind = p.get("type")
        if kind not in REPORT_KINDS:
            continue
        try:
            lat, lon = float(p["lat"]), float(p["lon"])
        except (KeyError, TypeError, ValueError):
            continue
        mag = str(p.get("magnitude") or "").strip()
        if mag in ("0", "0.0", "0.00", "None"):
            mag = ""
        unit = UNITS.get(str(p.get("unit") or "").upper(), str(p.get("unit") or "").lower()) if mag else ""
        out.append(Report(kind, lat, lon, _dt(p.get("valid")), mag, unit,
                          _city(p.get("city")), str(p.get("st") or p.get("state") or ""),
                          str(p.get("remark") or "").strip()))
    return out


def in_bbox(lat: float, lon: float, bbox: tuple[float, float, float, float]) -> bool:
    w, s, e, n = bbox
    return w <= lon <= e and s <= lat <= n


def rings_touch(rings: list[Ring], bbox: tuple[float, float, float, float]) -> bool:
    w, s, e, n = bbox
    for r in rings:
        lats, lons = [p[0] for p in r], [p[1] for p in r]
        if max(lons) >= w and min(lons) <= e and max(lats) >= s and min(lats) <= n:
            return True
    return False
