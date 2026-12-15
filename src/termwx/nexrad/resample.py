"""Project a polar Level 3 scan onto a Web Mercator view (a radar.View) as an RGBA image.

For every output pixel we need its azimuth and range from the radar. That
geometry only depends on the site and the view, so it's cached; each new scan
then costs a couple of numpy lookups.
"""

from __future__ import annotations

import math
from functools import lru_cache

import numpy as np
from PIL import Image

from ..aviation import bearing_deg
from ..hf import haversine_km
from ..radar import TILE, View
from . import products as P
from .level3 import Scan

EARTH_M = 6371000.0  # same sphere as hf.haversine_km


@lru_cache(maxsize=4)
def _geometry(lat: float, lon: float, view: View) -> tuple[np.ndarray, np.ndarray]:
    """(azimuth in tenths of a degree as int16, ground range in m as float32) per output pixel."""
    cx, cy = view.center
    s = view.scale
    xs = cx + (np.arange(view.width) + 0.5 - view.width / 2) / s
    ys = cy + (np.arange(view.height) + 0.5 - view.height / 2) / s
    lons = np.radians(xs / TILE * 360.0 - 180.0)[None, :]
    lats = np.arctan(np.sinh(np.pi * (1 - 2 * ys / TILE)))[:, None]
    p1, l1 = math.radians(lat), math.radians(lon)
    dl = lons - l1
    cos_lats = np.cos(lats)
    a = np.sin((lats - p1) / 2) ** 2 + math.cos(p1) * cos_lats * np.sin(dl / 2) ** 2
    rng = (2 * EARTH_M * np.arcsin(np.sqrt(np.clip(a, 0, 1)))).astype(np.float32)
    y = np.sin(dl) * cos_lats
    x = math.cos(p1) * np.sin(lats) - math.sin(p1) * cos_lats * np.cos(dl)
    az = np.degrees(np.arctan2(y, x)) % 360.0
    return (np.round(az * 10).astype(np.int32) % 3600).astype(np.int16), rng


def levels(scan: Scan, view: View) -> np.ndarray:
    """The scan's raw level under every pixel of the view (0, i.e. no data, outside its range)."""
    az10, rng = _geometry(round(scan.lat, 4), round(scan.lon, 4), view)
    radial = scan.lut[az10]
    slant = rng / max(math.cos(math.radians(scan.elevation)), 0.5)
    gate = ((slant - scan.first_gate_m) // scan.gate_m).astype(np.int32)
    ok = (radial >= 0) & (gate >= 0) & (gate < scan.gates)
    out = np.zeros(az10.shape, np.uint8)
    out[ok] = scan.data[radial[ok], gate[ok]]
    return out


def render(scan: Scan, view: View, product: P.Product) -> Image.Image:
    """The scan as an RGBA image the size of the view, transparent where there's nothing to show."""
    rgba = scan.palette(product)[levels(scan, view)]
    return Image.fromarray(rgba, "RGBA")


def sample(scan: Scan, lat: float, lon: float) -> float | str | None:
    """The scan's value at a point: a number in native units, "RF", or None."""
    rng = haversine_km(scan.lat, scan.lon, lat, lon) * 1000.0
    slant = rng / max(math.cos(math.radians(scan.elevation)), 0.5)
    return scan.value_at(bearing_deg(scan.lat, scan.lon, lat, lon), slant)


def outside(scan: Scan, view: View) -> Image.Image:
    """An "L" mask, 255 where the view is beyond the scan's range (where the mosaic may show)."""
    _, rng = _geometry(round(scan.lat, 4), round(scan.lon, 4), view)
    slant = rng / max(math.cos(math.radians(scan.elevation)), 0.5)
    return Image.fromarray(np.where(slant >= scan.range_m, 255, 0).astype(np.uint8), "L")


def extends_past(scan: Scan, view: View) -> bool:
    """Whether any part of the view lies beyond the scan's range."""
    w, s, e, n = view.bounds()
    corners = ((n, w), (n, e), (s, w), (s, e))
    return any(haversine_km(scan.lat, scan.lon, la, lo) * 1000.0 > scan.range_m for la, lo in corners)
