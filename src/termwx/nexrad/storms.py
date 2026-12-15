"""Storm markers from the radar's own algorithms (NEXRAD Level 3 graphic products).

- storm tracking (58, NST): each storm cell's ID, position, where it has been and its
  15–60 minute forecast track (packets 15, 23, 24), plus movement from the text table
- hail (59, NHI): probability of hail and of severe hail, and the largest expected size
  (packet 19; exact size and the cell ID come from the product's text pages)
- mesocyclones (141, NMD): circulation centres and radii (packets 20, 8, 23, 24), with
  strength rank, low-level rotational velocity and TVS flag from the text table
- tornado vortex signatures (61, NTV): packets 12 (TVS) and 26 (elevated TVS)

Positions in these packets are I/J offsets from the radar in 1/4 km, east and north.
"""

from __future__ import annotations

import math
import re
import struct
from dataclasses import dataclass, field
from datetime import datetime

from . import level3 as L3

KM_PER_NM = 1.852
EARTH_KM = 6371.0
CODES = {58: "cells", 59: "hail", 61: "tvs", 141: "mesos"}

LatLon = tuple[float, float]


@dataclass
class Cell:
    id: str
    lat: float
    lon: float
    past: list[LatLon] = field(default_factory=list)  # oldest first, ending at the current position
    forecast: list[LatLon] = field(default_factory=list)  # current position, then +15, +30, … min
    from_deg: float | None = None  # movement: the direction it comes from (like wind)
    speed_kt: float | None = None


@dataclass
class Hail:
    id: str
    lat: float
    lon: float
    posh: int  # probability of severe hail (≥ 1 in), %
    poh: int  # probability of any hail, %
    size_in: float  # largest expected stone, inches


@dataclass
class Meso:
    id: str
    lat: float
    lon: float
    radius_km: float
    rank: int | None = None  # strength rank: 5+ is a mesocyclone worth watching
    storm: str = ""
    low_rv_kt: int | None = None  # low-level rotational velocity
    base_kft: str = ""  # "<8" when the base is below the lowest tilt
    tvs: bool = False
    track: list[LatLon] = field(default_factory=list)
    forecast: list[LatLon] = field(default_factory=list)


@dataclass
class Tvs:
    lat: float
    lon: float
    elevated: bool = False


@dataclass
class Markers:
    time: datetime | None = None
    cells: list[Cell] = field(default_factory=list)
    hail: list[Hail] = field(default_factory=list)
    mesos: list[Meso] = field(default_factory=list)
    tvs: list[Tvs] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.cells or self.hail or self.mesos or self.tvs)

    def merge(self, other: Markers | None) -> Markers:
        if other is None:
            return self
        return Markers(self.time or other.time, self.cells + other.cells, self.hail + other.hail,
                       self.mesos + other.mesos, self.tvs + other.tvs)

    def nearest(self, lat: float, lon: float, within_km: float = 8.0) -> list[str]:
        """Short descriptions of the markers near a point (for the sample cursor)."""
        out = []
        for c in self.cells:
            if _km(lat, lon, c.lat, c.lon) <= within_km:
                mv = f" from {c.from_deg:.0f}° at {c.speed_kt:.0f} kt" if c.speed_kt is not None else ""
                out.append(f"cell {c.id}{mv}")
        for h in self.hail:
            if _km(lat, lon, h.lat, h.lon) <= within_km and h.poh > 0:
                out.append(f"hail {h.posh}% severe, up to {h.size_in:.2f} in")
        for m in self.mesos:
            if _km(lat, lon, m.lat, m.lon) <= max(within_km, m.radius_km):
                out.append(f"meso rank {m.rank}" if m.rank is not None else "circulation")
        for t in self.tvs:
            if _km(lat, lon, t.lat, t.lon) <= within_km:
                out.append("elevated TVS" if t.elevated else "TVS")
        return out


class StormDecodeError(L3.DecodeError):
    pass


# ── geometry ───────────────────────────────────────────────────────────────
def _km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 2 * EARTH_KM * math.asin(min(1.0, math.sqrt(a)))


def _destination(lat: float, lon: float, az_deg: float, km: float) -> LatLon:
    p1, l1, th, d = math.radians(lat), math.radians(lon), math.radians(az_deg), km / EARTH_KM
    p2 = math.asin(math.sin(p1) * math.cos(d) + math.cos(p1) * math.sin(d) * math.cos(th))
    l2 = l1 + math.atan2(math.sin(th) * math.sin(d) * math.cos(p1), math.cos(d) - math.sin(p1) * math.sin(p2))
    return round(math.degrees(p2), 5), round((math.degrees(l2) + 540) % 360 - 180, 5)


def _bearing(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2, dl = math.radians(lat1), math.radians(lat2), math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return math.degrees(math.atan2(y, x)) % 360


def _azran(i: int, j: int) -> tuple[float, float]:
    x, y = i / 4.0, j / 4.0
    return (math.degrees(math.atan2(x, y)) % 360, math.hypot(x, y))


# ── packets ────────────────────────────────────────────────────────────────
def _packets(s: bytes, pos: int, end: int):
    """(code, payload) for each packet in [pos, end)."""
    while pos + 4 <= end:
        code, length = struct.unpack_from(">HH", s, pos)
        yield code, s[pos + 4 : pos + 4 + length]
        pos += 4 + length


def _layers(m: bytes):
    off = L3._int(m, 55) * 2
    if off <= 0:
        return
    s = m[off:]
    if L3._hw(s, 1) != -1 or L3._hw(s, 2) != 1:
        raise StormDecodeError("bad symbology block header")
    layers, pos = L3._hw(s, 5), 10
    for _ in range(layers):
        length = struct.unpack_from(">i", s, pos + 2)[0]
        pos += 6
        yield from _packets(s, pos, min(len(s), pos + length))
        pos += length


def _points(payload: bytes) -> list[tuple[int, int]]:
    n = len(payload) // 4
    return [struct.unpack_from(">hh", payload, k * 4) for k in range(n)]


def _track(payload: bytes) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
    """Packet 23/24 contents: (symbol positions from packet 2, polyline from packet 6)."""
    marks: list[tuple[int, int]] = []
    line: list[tuple[int, int]] = []
    for code, body in _packets(payload, 0, len(payload)):
        if code == 2 and len(body) >= 4:
            marks.append(struct.unpack_from(">hh", body, 0))
        elif code == 6:
            line += _points(body)
    return marks, line


def _text(m: bytes) -> list[str]:
    """Printable lines from the graphic and tabular alphanumeric blocks."""
    out: list[str] = []
    for n in (57, 59):
        off = L3._int(m, n) * 2
        if off > 0:
            out += [ln.strip() for ln in re.findall(r"[ -~]{16,}", m[off:].decode("latin1"))]
    return [ln[1:].strip() if ln.startswith("P ") else ln for ln in out]  # "P": the 80-char line length


# ── decoding ───────────────────────────────────────────────────────────────
def decode(raw: bytes) -> Markers:
    """One storm product's markers. A header-only "no data" product gives none."""
    try:
        m = raw[L3._find_message(raw) :]
        code = L3._hw(m, 1)
        if code not in CODES:
            raise StormDecodeError(f"product {code} isn't a storm product")
        lat, lon = L3._int(m, 11) / 1000.0, L3._int(m, 13) / 1000.0
        when = L3._when(L3._hw(m, 21), L3._int(m, 22))
        out = Markers(when)
        if len(m) <= L3.HEADER:
            return out
        packets = list(_layers(m))
        text = _text(m)
        at = lambda i, j: _destination(lat, lon, *_azran(i, j))
        if code == 58:
            out.cells = _cells(packets, text, at)
        elif code == 59:
            out.hail = _hail(packets, text, at)
        elif code == 141:
            out.mesos = _mesos(packets, text, at)
        else:
            out.tvs = [Tvs(*at(*struct.unpack_from(">hh", body, 0)), elevated=c == 26)
                       for c, body in packets if c in (12, 26) and len(body) >= 4]
        return out
    except L3.DecodeError:
        raise
    except (struct.error, IndexError, ValueError) as e:
        raise StormDecodeError(f"corrupt storm product: {e}") from e


def _columns(text: list[str], keys: tuple[str, ...]) -> list[dict[str, str]]:
    """The graphic pages' column tables: a row per key ("STORM ID", "AZ/RAN", …), a column
    per storm cell, 10 characters wide. Returns one {key: cell text} per column."""
    out: list[dict[str, str]] = []
    rows: dict[str, str] = {}
    for ln in text:
        key = next((k for k in keys if ln.startswith(k)), None)
        if key is None:
            continue
        rows[key] = ln[len(key) :]
        if len(rows) == len(keys):
            ids = rows[keys[0]].split()
            cols = {k: re.findall(r"NEW|NO DATA|-?\d+(?:\.\d+)?/\s*-?\d+(?:\.\d+)?|-?\d+\.\d+", v)
                    for k, v in rows.items() if k != keys[0]}
            for n, cid in enumerate(ids):
                col = {keys[0]: cid}
                for k, vals in cols.items():
                    col[k] = vals[n] if n < len(vals) else ""
                out.append(col)
            rows = {}
    return out


def _pair(s: str) -> tuple[float, float] | None:
    m = re.match(r"(-?\d+(?:\.\d+)?)/\s*(-?\d+(?:\.\d+)?)$", s)
    return (float(m.group(1)), float(m.group(2))) if m else None


def _cells(packets, text, at) -> list[Cell]:
    moves = {c["STORM ID"]: mv for c in _columns(text, ("STORM ID", "FCST MVT")) if (mv := _pair(c["FCST MVT"]))}
    cells: list[Cell] = []
    by_pos: dict[tuple[int, int], Cell] = {}
    for code, body in packets:
        if code == 15 and len(body) >= 6:
            i, j = struct.unpack_from(">hh", body, 0)
            cid = body[4:6].decode("latin1").strip()
            c = Cell(cid, *at(i, j))
            c.from_deg, c.speed_kt = moves.get(cid, (None, None))
            cells.append(c)
            by_pos[(i, j)] = c
        elif code in (23, 24):
            marks, line = _track(body)
            # Each track starts (packet 6) at its cell's current position; else it follows the cell's packets.
            owner = by_pos.get(line[0]) if line else None
            owner = owner or (cells[-1] if cells else None)
            if owner is None:
                continue
            pts = [at(i, j) for i, j in (line or marks)]
            if code == 23:
                owner.past = list(reversed(pts)) if line else [*pts, (owner.lat, owner.lon)]
            else:
                owner.forecast = pts if line else [(owner.lat, owner.lon), *pts]
    for c in cells:  # the pages only list the first few dozen cells; the rest move as forecast
        if c.speed_kt is None and len(c.forecast) >= 2:
            (la0, lo0), (la1, lo1) = c.forecast[0], c.forecast[1]
            c.speed_kt = round(_km(la0, lo0, la1, lo1) / KM_PER_NM / 0.25)  # first step is 15 minutes
            c.from_deg = round((_bearing(la0, lo0, la1, lo1) + 180) % 360)
    return cells


def _hail(packets, text, at) -> list[Hail]:
    table = []  # (id, azimuth °, range km, POSH, POH, size in)
    for c in _columns(text, ("STORM ID", "AZ/RAN", "POSH/POH", "MAX HAIL SIZE")):
        azr, pp = _pair(c["AZ/RAN"]), _pair(c["POSH/POH"])
        if azr and pp and c["MAX HAIL SIZE"]:
            table.append((c["STORM ID"], azr[0], azr[1] * KM_PER_NM, int(pp[0]), int(pp[1]), float(c["MAX HAIL SIZE"])))
    out: list[Hail] = []
    for code, body in packets:
        if code != 19 or len(body) < 10:
            continue
        i, j, poh, posh, size = struct.unpack_from(">5h", body, 0)
        if poh < 0 or posh < 0:  # -999: beyond the algorithm's range
            continue
        az, rng = _azran(i, j)
        best = min(table, key=lambda r: _polar_km(az, rng, r[1], r[2]), default=None)
        if best is not None and _polar_km(az, rng, best[1], best[2]) < 4.0:
            out.append(Hail(best[0], *at(i, j), best[3], best[4], best[5]))
        else:
            out.append(Hail("", *at(i, j), posh, poh, float(size)))
    return out


def _polar_km(az1: float, r1: float, az2: float, r2: float) -> float:
    a1, a2 = math.radians(az1), math.radians(az2)
    return math.hypot(r1 * math.sin(a1) - r2 * math.sin(a2), r1 * math.cos(a1) - r2 * math.cos(a2))


_NMD_ROW = re.compile(
    r"^(\d+)\s+\d+/\s*\d+\s+(\d+)\s+(\S+)\s+(\d+)\s+\d+\s+([<>]?\s*\d+)\s+[<>]?\s*\d+\s+\d+\s+\d+\s+\d+\s+([YN])\b")


def _mesos(packets, text, at) -> list[Meso]:
    info = {}
    for ln in text:
        if r := _NMD_ROW.match(ln):
            info[r.group(1)] = (int(r.group(2)), r.group(3), int(r.group(4)), r.group(5).replace(" ", ""),
                                r.group(6) == "Y")
    mesos: list[Meso] = []
    by_pos: dict[tuple[int, int], Meso] = {}
    for code, body in packets:
        if code == 20:
            for k in range(len(body) // 8):
                i, j, _kind, radius = struct.unpack_from(">4h", body, k * 8)
                m = Meso("", *at(i, j), radius_km=max(0.5, radius / 4.0))
                mesos.append(m)
                by_pos[(i, j)] = m
        elif code == 8 and len(body) >= 6:
            _color, i, j = struct.unpack_from(">3h", body, 0)
            cid = body[6:].decode("latin1").strip()
            m = by_pos.get((i, j))
            if m is not None and cid:
                m.id = cid
                if cid in info:
                    m.rank, m.storm, m.low_rv_kt, m.base_kft, m.tvs = info[cid]
        elif code in (23, 24):
            _, line = _track(body)
            owner = by_pos.get(line[0]) if line else None
            if owner is None:
                continue
            pts = [at(i, j) for i, j in line]
            if code == 23:
                owner.track = list(reversed(pts))
            else:
                owner.forecast = pts
    return mesos
