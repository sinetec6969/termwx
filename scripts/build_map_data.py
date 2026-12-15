"""Regenerate the radar basemap: src/termwx/data/map_{states,counties,county_fips,places}.json.gz.

IEM serves radar tiles but no boundary layers, so termwx ships simplified
outlines from Natural Earth (public domain). Run occasionally (borders rarely move):

    .venv/bin/python scripts/build_map_data.py [DIR]

DIR, if given, holds the Natural Earth .geojson files already downloaded.

Layout (all coordinates are integers in thousandths of a degree):
    states:   [{"id": "NC", "rings": [[minx, miny, maxx, maxy, x0, y0, x1, y1, …], …]}, …]
              US states carry their postal code; Canadian and Mexican provinces an empty id.
    counties: [[minx, miny, maxx, maxy, x0, y0, …], …]
    county_fips: [37119, …], the county FIPS code of each ring in counties, in the same order
                 (watches are issued by county; see radar.county_rings)
    places:   [[name, lat, lon, pop_max], …], most populous first
"""

from __future__ import annotations

import gzip
import json
import sys
from pathlib import Path

import httpx

from termwx.api.http import USER_AGENT

NE = "https://raw.githubusercontent.com/nvkelso/natural-earth-vector/master/geojson/"
OUT = Path(__file__).resolve().parents[1] / "src" / "termwx" / "data"
COUNTRIES = {"USA", "CAN", "MEX"}
# Generous box around the area the IEM CONUS composite covers (plus Alaska/Hawaii outlines,
# which cost little and keep the map honest if someone pans there).
BOX = (-180.0, 15.0, -50.0, 72.0)
STATE_TOL = 0.01
COUNTY_TOL = 0.006


def fetch(name: str) -> dict:
    if len(sys.argv) > 1:  # a directory that already holds the .geojson files
        return json.loads((Path(sys.argv[1]) / f"{name}.geojson").read_text())
    url = f"{NE}{name}.geojson"
    print("fetching", url)
    r = httpx.get(url, headers={"User-Agent": USER_AGENT}, timeout=120, follow_redirects=True)
    r.raise_for_status()
    return r.json()


def simplify(pts: list[tuple[float, float]], tol: float) -> list[tuple[float, float]]:
    """Douglas–Peucker, iterative so long coastlines don't hit the recursion limit."""
    if len(pts) < 4:
        return pts
    keep = [False] * len(pts)
    keep[0] = keep[-1] = True
    stack = [(0, len(pts) - 1)]
    tol2 = tol * tol
    while stack:
        a, b = stack.pop()
        (ax, ay), (bx, by) = pts[a], pts[b]
        dx, dy = bx - ax, by - ay
        seg2 = dx * dx + dy * dy
        best, best_d = -1, tol2
        for i in range(a + 1, b):
            px, py = pts[i]
            if seg2 == 0:
                d = (px - ax) ** 2 + (py - ay) ** 2
            else:
                t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / seg2))
                d = (px - ax - t * dx) ** 2 + (py - ay - t * dy) ** 2
            if d > best_d:
                best, best_d = i, d
        if best >= 0:
            keep[best] = True
            stack += [(a, best), (best, b)]
    return [p for p, k in zip(pts, keep) if k]


def rings_of(geom: dict) -> list[list[tuple[float, float]]]:
    if geom["type"] == "Polygon":
        polys = [geom["coordinates"]]
    elif geom["type"] == "MultiPolygon":
        polys = geom["coordinates"]
    else:
        return []
    return [[(x, y) for x, y, *_ in ring] for poly in polys for ring in poly]


def encode(ring: list[tuple[float, float]], tol: float) -> list[int] | None:
    xs, ys = [p[0] for p in ring], [p[1] for p in ring]
    if max(xs) < BOX[0] or min(xs) > BOX[2] or max(ys) < BOX[1] or min(ys) > BOX[3]:
        return None
    pts = simplify(ring, tol)
    q: list[tuple[int, int]] = []
    for x, y in pts:
        p = (round(x * 1000), round(y * 1000))
        if not q or p != q[-1]:
            q.append(p)
    if len(q) < 4:  # a closed ring needs at least a triangle plus the closing point
        return None
    xs, ys = [p[0] for p in q], [p[1] for p in q]
    return [min(xs), min(ys), max(xs), max(ys)] + [v for p in q for v in p]


def write(name: str, data) -> None:
    path = OUT / name
    raw = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode()
    path.write_bytes(gzip.compress(raw, 9, mtime=0))
    print(f"{path.name}: {path.stat().st_size / 1024:.0f} KiB")


def main() -> None:
    states = []
    for f in fetch("ne_10m_admin_1_states_provinces_lakes")["features"]:
        p = f["properties"]
        if p.get("adm0_a3") not in COUNTRIES:
            continue
        rings = [r for r in (encode(r, STATE_TOL) for r in rings_of(f["geometry"])) if r]
        if rings:
            states.append({"id": (p.get("postal") or "") if p["adm0_a3"] == "USA" else "", "rings": rings})
    write("map_states.json.gz", states)

    counties, fips = [], []
    for f in fetch("ne_10m_admin_2_counties")["features"]:
        if f["properties"].get("ADM0_A3") != "USA":
            continue
        rings = [r for r in (encode(r, COUNTY_TOL) for r in rings_of(f["geometry"])) if r]
        counties += rings
        fips += [int(f["properties"]["CODE_LOCAL"])] * len(rings)
    write("map_counties.json.gz", counties)
    write("map_county_fips.json.gz", fips)

    places = []
    for f in fetch("ne_10m_populated_places_simple")["features"]:
        p = f["properties"]
        lon, lat = f["geometry"]["coordinates"][:2]
        if p.get("adm0_a3") not in COUNTRIES or not (BOX[0] <= lon <= BOX[2] and BOX[1] <= lat <= BOX[3]):
            continue
        name = p.get("nameascii") or p["name"]
        places.append([name, round(lat * 1000), round(lon * 1000), int(p.get("pop_max") or 0)])
    places.sort(key=lambda r: -r[3])
    write("map_places.json.gz", places)


if __name__ == "__main__":
    main()
