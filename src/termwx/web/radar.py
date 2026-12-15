"""Radar for the web page.

The interactive map (radar.js) gets raw single-site scans and draws them in the
browser with WebGL: this serves the scan loop, each scan as a compact binary
(gate bytes + azimuths + palette + value table), IEM mosaic tiles, the bundled
outlines, and warnings/TFRs as GeoJSON. Everything is cached, so several phones
looking at the same radar cost one set of upstream requests.

The older PNG path (the TUI's map pipeline, rendered server-side) stays for
browsers without WebGL2.
"""

from __future__ import annotations

import asyncio
import io
import json
import math
import re
import struct
import time
from collections import OrderedDict
from datetime import UTC, datetime
from importlib.resources import files
from urllib.parse import quote

import numpy as np
from PIL import Image

from .. import overlays as O
from .. import radar as R
from ..api import level3 as A3
from ..api import nws
from ..api import radar as AR
from ..api.http import FetchError
from ..config import MAX_PLACEFILES, parse_placefiles, placefile_url_ok
from ..hub import Hub
from ..nexrad import products as P
from ..nexrad import sites as S
from ..nexrad import storms as ST
from ..nexrad.level3 import DecodeError, Scan

ERRORS = (FetchError, KeyError, TypeError, ValueError, OSError, DecodeError)
LOOP_TTL = 60  # re-list the archive at most once a minute per site/product/tilt
SITE_REACH_KM = 460
MAX_STATES = 20  # NWS area query: a padded phone view ~800 mi across; the whole country would be silly
MOSAIC_Z = (3, 8)  # IEM N0Q is ~1 km: z8 is already finer than the data
STAMP = re.compile(r"^\d{12}$")
SCAN_KEY = re.compile(r"^[A-Z0-9]{3}_[A-Z0-9]{3}_\d{4}(_\d\d){5}$")
MAGIC = b"TWX1"
LATEST_TTL = 60  # IEM publishes a composite every 5 minutes
WARNINGS_TTL = 120
MAX_W, MAX_H = 1600, 2000
FRAME_CACHE = 64


class _Lru(OrderedDict):
    def __init__(self, maxsize: int):
        super().__init__()
        self.maxsize = maxsize

    def get(self, key, default=None):
        if key in self:
            self.move_to_end(key)
            return self[key]
        return default

    def put(self, key, value) -> None:
        self[key] = value
        self.move_to_end(key)
        while len(self) > self.maxsize:
            self.popitem(last=False)


class RadarService:
    def __init__(self, hub: Hub):
        self.hub = hub
        self.tiles = AR.TileCache()
        self._latest: tuple[float, datetime, bool] | None = None  # (fetched monotonic, time, stale)
        self._warnings = _Lru(16)  # states tuple → (fetched monotonic, warnings)
        self._layers = _Lru(FRAME_CACHE)  # (view, when) → radar layer or None
        self._pngs = _Lru(FRAME_CACHE)  # (view, when, counties, font) → PNG bytes
        self._locks: dict[tuple, asyncio.Lock] = {}
        self.sem = asyncio.Semaphore(AR.CONCURRENCY)
        self.scans = A3.ScanCache(240)  # scans and storm markers
        self._loops = _Lru(32)  # (site, product, tilt) → (fetched monotonic, frames)
        self._bins = _Lru(48)  # (scan key, product) → encoded bytes
        self._mosaic_png = _Lru(800)  # (stamp, z, x, y) → PNG bytes

    @staticmethod
    def view(lat: float, lon: float, span: float, w: int, h: int) -> R.View:
        span = min(R.SPANS_MI, key=lambda s: abs(s - span))
        return R.View(round(lat, 4), round(lon, 4), float(span), max(64, min(MAX_W, w)), max(64, min(MAX_H, h)))

    async def latest(self) -> tuple[datetime, bool]:
        now = time.monotonic()
        if self._latest is None or now - self._latest[0] > LATEST_TTL:
            when, stale = await AR.fetch_latest(self.hub.http)
            self._latest = (now, when, stale)
        return self._latest[1], self._latest[2]

    async def warnings(self, view: R.View) -> list:
        return await self.warnings_for(R.states_in_view(view))

    async def warnings_for(self, states: list[str]) -> list:
        states = tuple(sorted(states))
        hit = self._warnings.get(states)
        if hit and time.monotonic() - hit[0] < WARNINGS_TTL:
            return hit[1]
        try:
            warnings, _ = await nws.fetch_area_warnings(self.hub.http, list(states))
        except ERRORS:
            return hit[1] if hit else []  # keep the last ones; the radar itself is what matters
        self._warnings.put(states, (time.monotonic(), warnings))
        return warnings

    def tfrs(self, view: R.View) -> list:
        return [t for t in (self.hub.aviation.tfrs.data or []) if t.polygons and R.touches_view(t.polygons, view)]

    async def meta(self, view: R.View) -> dict:
        loc = self.hub.location
        home = (loc.lat, loc.lon) if loc else None
        if home is None or not R.in_coverage(*home):
            return {"covered": False, "frames": [],
                    "message": "Radar covers the contiguous US (NEXRAD composite from Iowa Environmental Mesonet)."}
        latest, stale = await self.latest()
        warnings = [w for w in await self.warnings(view) if R.touches_view(w.polygons, view)]
        legend = {}
        for w in sorted(warnings, key=lambda a: -R.warning_rank(a.event)):
            r, g, b = R.warning_color(w.event)[:3]
            legend.setdefault(w.event, f"#{r:02x}{g:02x}{b:02x}")
        return {
            "covered": True, "stale": stale,
            "frames": [AR.stamp(t) for t in R.frame_times(latest)],
            "view": {"lat": view.lat, "lon": view.lon, "span": view.span_mi, "w": view.width, "h": view.height},
            "home": {"lat": home[0], "lon": home[1]},
            "warnings": [{"event": e, "color": c} for e, c in legend.items()],
            "tfrs": len(self.tfrs(view)),
            "dbz": [{"dbz": d, "color": R.dbz_color(d)} for d in R.LEGEND_DBZ],
            "spans": list(R.SPANS_MI),
        }

    async def _layer(self, view: R.View, when: datetime) -> Image.Image | None:
        key = (view, when)
        if key in self._layers:
            return self._layers.get(key)
        z = R.tile_zoom(view)
        keys = R.tile_keys(view, z)
        tiles, failures = await AR.fetch_tiles(self.hub.http, when, z, keys, self.tiles, self.sem)
        layer = None if keys and failures == len(keys) else R.radar_layer(tiles, view, z)
        if layer is not None:
            self._layers.put(key, layer)
        return layer

    async def frame(self, view: R.View, when: datetime, scale: float = 1.0) -> bytes:
        counties = self.hub.config.radar.counties
        font_px = max(10, round(13 * scale))
        key = (view, when, counties, font_px)
        png = self._pngs.get(key)
        if png is not None:
            return png
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            png = self._pngs.get(key)
            if png is None:
                layer = await self._layer(view, when)
                warnings = [w for w in await self.warnings(view) if R.touches_view(w.polygons, view)]
                loc = self.hub.location
                home = (loc.lat, loc.lon) if loc else None
                png = await asyncio.to_thread(self._render, view, layer, warnings, self.tfrs(view), home,
                                              counties, font_px)
                self._pngs.put(key, png)
        self._locks.pop(key, None)
        return png

    @staticmethod
    def _render(view, layer, warnings, tfrs, home, counties, font_px) -> bytes:
        places = R.pick_places(view, 14, font_px * 0.6, font_px * 1.4)
        img = R.compose(R.basemap(view, counties), layer, view, warnings, tfrs, home, places, font_px)
        buf = io.BytesIO()
        img.convert("RGB").save(buf, "PNG", optimize=False, compress_level=3)
        return buf.getvalue()


# ── the interactive map ──────────────────────────────────────────────────────
def site_json(site: S.Site) -> dict:
    out = {"id": site.id, "name": site.name, "st": site.st, "lat": site.lat, "lon": site.lon}
    if site.tdwr:
        out["tdwr"] = True
    return out


def _hex(rgb) -> str:
    return "#{:02x}{:02x}{:02x}".format(*rgb[:3])


def product_json(p: P.Product, units: str, site: S.Site | None = None) -> dict:
    _, unit = P.display(p, 0.0, units)
    if p.reflectivity:
        legend = [{"label": f"{v:g}", "color": R.dbz_color(v)} for v in R.LEGEND_DBZ]
    else:
        legend = [{"label": P.label(p, v, units), "color": _hex(P.interpolate(p.stops, v))} for v in p.legend]
        if p.shows_rf:
            legend.append({"label": "RF", "color": _hex(P.RF_COLOR)})
    return {"key": p.key, "name": p.name, "short": p.short_name, "tilts": p.tilts_for(site), "unit": unit,
            "decimals": p.decimals, "scale": P.display(p, 1.0, units)[0], "legend": legend, "mosaic": p.reflectivity}


def _ll(points) -> list[list[float]]:
    return [[lon, lat] for lat, lon in points]


def markers_json(m: ST.Markers) -> dict:
    """Storm markers for the map, GeoJSON-ordered ([lon, lat]) where there are tracks."""
    hail = []
    for h in m.hail:
        color = R.hail_color(h)
        if color is not None:
            hail.append({"id": h.id, "lat": h.lat, "lon": h.lon, "posh": h.posh, "poh": h.poh,
                         "size": h.size_in, "color": _hex(color)})
    return {
        "cells": [{"id": c.id, "lat": c.lat, "lon": c.lon, "from": c.from_deg, "kt": c.speed_kt,
                   "past": _ll(c.past), "fcst": _ll(c.forecast)} for c in m.cells],
        "hail": hail,
        "mesos": [{"id": x.id, "lat": x.lat, "lon": x.lon, "r": x.radius_km, "rank": x.rank, "storm": x.storm,
                   "rv": x.low_rv_kt, "base": x.base_kft, "tvs": x.tvs} for x in m.mesos],
        "tvs": [{"lat": x.lat, "lon": x.lon, "elevated": x.elevated} for x in m.tvs],
    }


def product_for_key(key: str) -> P.Product | None:
    pid = key.split("_")[1] if "_" in key else ""
    return next((p for p in P.PRODUCTS.values() if pid in p.ids or pid in p.tdwr), None)


AZ_BINS = 720  # the browser gets every scan on a fixed 0.5° azimuth grid


def canonical(scan: Scan) -> np.ndarray:
    """The scan's levels on AZ_BINS fixed azimuth rows (row j = j × 0.5° … (j + 1) × 0.5°).

    Radials start wherever the antenna happened to be, so this lets one map mesh per
    site serve every frame; 1° products simply repeat each radial twice.
    """
    centers = (np.arange(AZ_BINS) * (3600 // AZ_BINS) + 3600 // AZ_BINS // 2) % 3600
    rows = scan.lut[centers]
    out = np.zeros((AZ_BINS, scan.gates), np.uint8)
    ok = rows >= 0
    out[ok] = scan.data[rows[ok]]
    return out


def encode_scan(scan: Scan, product: P.Product) -> bytes:
    """The wire format radar.js reads (little-endian):

    "TWX1", uint32 header length, header JSON (padded to 4 bytes), uint8 palette[256 × RGBA],
    uint8 levels[AZ_BINS × gates] (see canonical).
    """
    values = [None if math.isnan(v) else round(float(v), 4) for v in scan.values]
    head = json.dumps({
        "lat": scan.lat, "lon": scan.lon, "elevation": scan.elevation,
        "time": scan.time.isoformat().replace("+00:00", "Z"),
        "first_gate_m": scan.first_gate_m, "gate_m": scan.gate_m,
        "gates": scan.gates, "az_bins": AZ_BINS, "code": scan.code,
        "product": product.key, "values": values, "rf": scan.rf_level,
    }, separators=(",", ":")).encode()
    head += b" " * (-len(head) % 4)
    return b"".join((
        MAGIC, struct.pack("<I", len(head)), head, scan.palette(product).tobytes(), canonical(scan).tobytes(),
    ))


def _outline(name: str) -> bytes:
    return (files("termwx") / "data" / name).read_bytes()


MAP_FILES = {"states": "map_states.json.gz", "counties": "map_counties.json.gz", "places": "map_places.json.gz"}


class MapService:
    """The interactive map's data: one per app, sharing RadarService's caches."""

    def __init__(self, radar: RadarService):
        self.radar = radar
        self.hub = radar.hub

    @staticmethod
    def outline_gz(name: str) -> bytes | None:
        """The bundled outlines, still gzipped: [bbox…, lon×1000, lat×1000, …] rings (see build_map_data.py)."""
        return _outline(MAP_FILES[name]) if name in MAP_FILES else None

    @staticmethod
    def sites_json() -> list[dict]:
        return [site_json(s) for s in S.all_sites()]

    def home(self) -> tuple[float, float] | None:
        loc = self.hub.location
        return (loc.lat, loc.lon) if loc else None

    def site(self) -> S.Site | None:
        home = self.home()
        if home is None:
            return None
        site = S.resolve(self.hub.config.radar.site, *home)
        return site if site.distance_km(*home) <= SITE_REACH_KM or self.hub.config.radar.site != "auto" else None

    def state(self) -> dict:
        cfg, units = self.hub.config.radar, self.hub.config.units
        home, site = self.home(), self.site()
        product = P.pick(cfg.product, site)
        return {
            "home": {"lat": home[0], "lon": home[1]} if home else None,
            "site": site_json(site) if site else None,
            "site_setting": cfg.site,
            "product": product.key,
            "tilt": max(0, min(cfg.tilt, product.tilts_for(site) - 1)),
            "basemap": cfg.basemap,
            "counties": cfg.counties,
            "markers": cfg.markers,
            "layers": list(cfg.layers),
            "layer_names": O.LAYERS,
            "placefiles": [self._placefile_state(pf) for pf in cfg.placefiles],
            "max_placefiles": MAX_PLACEFILES,
            "span_mi": cfg.span_mi,
            "units": units,
            "mosaic": bool(home and R.in_coverage(*home)),
            "products": [product_json(p, units, site) for p in P.for_site(site)],
        }

    def update(self, data: dict) -> str | None:
        """Apply a settings change from a phone. Returns an error message, or None."""
        cfg = self.hub.config.radar
        if "site" in data:
            sid = str(data["site"])
            if sid != "auto" and S.get(sid) is None:
                return f"unknown radar site {sid}"
            cfg.site = "auto" if sid == "auto" else S.get(sid).id
        if "product" in data:
            if data["product"] not in P.PRODUCTS:
                return "unknown product"
            cfg.product = data["product"]
            cfg.tilt = min(cfg.tilt, self._max_tilt())
        if "tilt" in data:
            try:
                cfg.tilt = max(0, min(self._max_tilt(), int(data["tilt"])))
            except (TypeError, ValueError):
                return "bad tilt"
        if "basemap" in data:
            if data["basemap"] not in ("outlines", "streets"):
                return "unknown basemap"
            cfg.basemap = data["basemap"]
        if "counties" in data:
            cfg.counties = bool(data["counties"])
        if "markers" in data:
            cfg.markers = bool(data["markers"])
        if "layers" in data:
            if not isinstance(data["layers"], list):
                return "layers must be a list"
            cfg.layers = [k for k in O.LAYERS if k in data["layers"]]
        if "placefiles" in data:
            items = data["placefiles"]
            if not isinstance(items, list) or len(items) > MAX_PLACEFILES:
                return f"placefiles must be a list of at most {MAX_PLACEFILES}"
            bad = [it.get("url") for it in items if not isinstance(it, dict) or not placefile_url_ok(it.get("url"))]
            if bad:
                return "a placefile URL must start with http:// or https://"
            cfg.placefiles = parse_placefiles(items)
        if "span_mi" in data:
            try:
                span = float(data["span_mi"])
            except (TypeError, ValueError):
                return "bad span"
            if math.isfinite(span):
                cfg.span_mi = max(10.0, min(1500.0, span))
        self.hub._save()
        self.hub._changed("radar")
        return None

    def _max_tilt(self) -> int:
        """The highest tilt the configured product has at the current site."""
        site = self.site()
        return max(0, P.pick(self.hub.config.radar.product, site).tilts_for(site) - 1)

    async def loop(self, site: S.Site, product: P.Product, tilt: int) -> dict:
        key = (site.id, product.key, tilt)
        hit = self.radar._loops.get(key)
        if hit is None or time.monotonic() - hit[0] > LOOP_TTL:
            lock = self.radar._locks.setdefault(("loop", *key), asyncio.Lock())
            async with lock:
                hit = self.radar._loops.get(key)
                if hit is None or time.monotonic() - hit[0] > LOOP_TTL:
                    frames, failed = await A3.load_loop(self.hub.http, site, product, tilt, self.radar.scans)
                    hit = (time.monotonic(), [(k, s.time, s.elevation) for k, s in frames], failed)
                    if frames:
                        self.radar._loops.put(key, hit)
        frames = hit[1]
        out = {"site": site_json(site), "product": product.key, "tilt": tilt,
               "frames": [{"key": k, "time": t.isoformat().replace("+00:00", "Z"), "elevation": el}
                          for k, t, el in frames]}
        if not frames:
            out["error"] = f"no {product.name.lower()} from {site.id} right now"
        return out

    async def markers(self, site: S.Site, product: P.Product, tilt: int) -> dict:
        """The radar's storm markers for each frame of the loop, keyed by frame time."""
        loop = await self.loop(site, product, tilt)
        times = [datetime.fromisoformat(f["time"]) for f in loop["frames"]]
        got = await A3.load_markers(self.hub.http, site, times, self.radar.scans)
        return {"site": site.id, "frames": {t.isoformat().replace("+00:00", "Z"): markers_json(m)
                                            for t, m in got.items()}}

    async def scan_bin(self, key: str, product_key: str | None = None) -> bytes | None:
        if not SCAN_KEY.match(key):
            return None
        product = P.PRODUCTS.get(product_key or "") or product_for_key(key)
        if product is None or key.split("_")[1] not in (*product.ids, *product.tdwr):
            return None
        hit = self.radar._bins.get((key, product.key))
        if hit is not None:
            return hit
        if A3.key_time(key) is None:
            return None
        scan = await A3.fetch_product_scan(self.hub.http, key, product, self.radar.scans)
        data = await asyncio.to_thread(encode_scan, scan, product)
        self.radar._bins.put((key, product.key), data)
        return data

    async def mosaic_frames(self) -> list[str]:
        home = self.home()
        if home is None or not R.in_coverage(*home):
            return []
        latest, _ = await self.radar.latest()
        return [AR.stamp(t) for t in R.frame_times(latest)]

    async def mosaic_tile(self, stamp: str, z: int, x: int, y: int,
                          hole: tuple[float, float, float] | None = None) -> bytes | None:
        """One IEM mosaic tile as PNG. `hole` = (lat, lon, radius m) is cut out (the site's own range)."""
        if not STAMP.match(stamp) or not (MOSAIC_Z[0] <= z <= MOSAIC_Z[1]) or not (0 <= x < 2**z and 0 <= y < 2**z):
            return None
        key = (stamp, z, x, y, hole)
        hit = self.radar._mosaic_png.get(key)
        if hit is not None:
            return hit
        when = datetime.strptime(stamp, "%Y%m%d%H%M").replace(tzinfo=UTC)
        async with self.radar.sem:
            raw = await self.hub.http.get_bytes(AR.tile_url(when, z, x, y))
        img = await asyncio.to_thread(AR.decode, raw)
        if hole is not None:
            img = await asyncio.to_thread(cut_hole, img, z, x, y, *hole)
        buf = io.BytesIO()
        img.save(buf, "PNG", compress_level=3)
        png = buf.getvalue()
        self.radar._mosaic_png.put(key, png)
        return png

    def _placefile_state(self, pf) -> dict:
        got = self.hub.radar_placefiles.loaded(pf.url)
        return {"url": pf.url, "enabled": pf.enabled, "title": got.title if got else "",
                "error": got.error if got else "", "items": len(got.placefile) if got and got.placefile else 0}

    async def placefiles(self, west: float, south: float, east: float, north: float) -> dict:
        urls = [p.url for p in self.hub.config.radar.placefiles if p.enabled]
        loaded = await self.hub.radar_placefiles.get(self.hub.http, urls)
        fc = placefile_geojson(loaded, (west, south, east, north))
        fc["status"] = [{"url": x.url, "title": x.title, "error": x.error, "stale": x.stale} for x in loaded]
        return fc

    async def overlays(self, west: float, south: float, east: float, north: float) -> dict:
        """The overlay layers switched on ([radar] layers) in the box, as one GeoJSON FeatureCollection.

        Feature kinds: warning, watch (one polygon per county), tfr, outlook, md, report (points)."""
        layers = self.hub.config.radar.layers
        bbox = (west, south, east, north)
        features = []
        states = R.states_in_bbox(west, south, east, north)
        if ("warnings" in layers or "watches" in layers) and len(states) <= MAX_STATES:
            for w in sorted(await self.radar.warnings_for(states), key=lambda a: -R.warning_rank(a.event)):
                watch = R.is_watch(w)
                if ("watches" if watch else "warnings") not in layers:
                    continue
                props = {"kind": "watch" if watch else "warning", "event": w.event,
                         "color": _hex(R.warning_color(w.event)), "rank": R.warning_rank(w.event),
                         "headline": getattr(w, "headline", "") or "",
                         "ends": _iso(getattr(w, "ends", None) or getattr(w, "expires", None))}
                if watch:
                    features += [_ring_feature(r, props) for r in R.county_rings(w.counties)
                                 if r[2] >= west * 1000 and r[0] <= east * 1000
                                 and r[3] >= south * 1000 and r[1] <= north * 1000]
                else:
                    features += [_polygon(poly, props) for poly in w.polygons]
        if "tfrs" in layers:
            for t in self.hub.aviation.tfrs.data or []:
                for poly in t.polygons:
                    features.append(_polygon(poly, {"kind": "tfr", "color": "#bf5af2", "event": "TFR",
                                                    "headline": f"{t.notam_id} {t.title}".strip()}))
        ov = (await self.hub.radar_overlays.get(self.hub.http, layers)).in_view(bbox)
        for o in ov.outlook:
            props = {"kind": "outlook", "label": o.label, "name": o.name, "rank": o.rank, "color": o.color,
                     "fill": o.fill}
            features += [_polygon(poly, props) for poly in o.polygons]
        for m in ov.mds:
            props = {"kind": "md", "number": m.number, "concerning": m.concerning, "color": R.MD_LINE,
                     "ends": _iso(m.expires)}
            features += [_polygon(poly, props) for poly in m.polygons]
        for r in ov.reports:
            features.append({"type": "Feature", "geometry": {"type": "Point", "coordinates": [round(r.lon, 4), round(r.lat, 4)]},
                             "properties": {"kind": "report", "type": r.kind, "letter": r.letter, "color": r.color,
                                            "text": r.text, "time": _iso(r.when), "tornado": r.kind == "T"}})
        return {"type": "FeatureCollection", "features": features}


def cut_hole(img: Image.Image, z: int, x: int, y: int, lat: float, lon: float, radius_m: float) -> Image.Image:
    """Make the tile transparent within radius_m of (lat, lon)."""
    n = 2**z
    size = img.size[0]
    k = np.arange(size) + 0.5
    lons = np.radians((x + k / size) / n * 360.0 - 180.0)[None, :]
    lats = np.arctan(np.sinh(np.pi * (1 - 2 * (y + k / size) / n)))[:, None]
    p1, l1 = math.radians(lat), math.radians(lon)
    a = np.sin((lats - p1) / 2) ** 2 + math.cos(p1) * np.cos(lats) * np.sin((lons - l1) / 2) ** 2
    inside = 2 * 6371000.0 * np.arcsin(np.sqrt(np.clip(a, 0, 1))) < radius_m
    if not inside.any():
        return img
    img = img.convert("RGBA")
    alpha = np.asarray(img.getchannel("A")).copy()
    alpha[inside] = 0
    img.putalpha(Image.fromarray(alpha, "L"))
    return img


def _css(c: tuple[int, int, int, int]) -> str:
    return f"rgb({c[0]},{c[1]},{c[2]})"


def placefile_geojson(loaded: list, bbox: tuple[float, float, float, float]) -> dict:
    """Enabled placefiles as one FeatureCollection, plus the icon sheets their icons need.

    Feature properties: g (poly, line, icon, text), th (Threshold, nm: the page hides an item
    when the view's center-to-edge distance is larger), pf (which placefile), and per kind
    color/op/width, img (a map image id the page builds: "pfi:<sheet>:<n>" cuts icon n out of a
    sheet, "pft:<color>:<px>:<text>" renders text), angle, off ([x, y] px), hover."""
    w, s, e, n = bbox
    features: list[dict] = []
    sheets: dict[str, dict] = {}

    def inside(lat: float, lon: float) -> bool:
        return w <= lon <= e and s <= lat <= n

    def touches(pts) -> bool:
        lats, lons = [p[0] for p in pts], [p[1] for p in pts]
        return max(lons) >= w and min(lons) <= e and max(lats) >= s and min(lats) <= n

    def coords(pts) -> list:
        return [[round(lon, 5), round(lat, 5)] for lat, lon in pts]

    for i, got in enumerate(loaded):
        pf = got.placefile
        if pf is None:
            continue
        for poly in pf.polygons:
            if touches(poly.points):
                ring = coords(poly.points)
                ring.append(ring[0])
                features.append({"type": "Feature", "geometry": {"type": "Polygon", "coordinates": [ring]},
                                 "properties": {"g": "poly", "pf": i, "th": poly.threshold, "color": _css(poly.color),
                                                "op": round(poly.color[3] / 255, 3)}})
        for ln in pf.lines:
            if touches(ln.points):
                features.append({"type": "Feature", "geometry": {"type": "LineString", "coordinates": coords(ln.points)},
                                 "properties": {"g": "line", "pf": i, "th": ln.threshold, "color": _css(ln.color),
                                                "op": round(ln.color[3] / 255, 3), "width": ln.width,
                                                "hover": ln.hover}})
        for ic in pf.icons:
            f = pf.icon_files.get(ic.file)
            if f is None or ic.file not in got.sheets or not inside(ic.lat, ic.lon):
                continue
            sid = f"{i}-{ic.file}"
            sheets.setdefault(sid, {"url": "/radar/placefile-sheet?u=" + quote(f.url, safe=""), "w": f.w, "h": f.h})
            features.append({"type": "Feature", "geometry": {"type": "Point", "coordinates": [round(ic.lon, 5), round(ic.lat, 5)]},
                             "properties": {"g": "icon", "pf": i, "th": ic.threshold, "img": f"pfi:{sid}:{ic.index}",
                                            "angle": ic.angle, "off": [f.w / 2 - f.hx + ic.dx, f.h / 2 - f.hy - ic.dy],
                                            "hover": ic.hover}})
        for tx in pf.texts:
            if not inside(tx.lat, tx.lon):
                continue
            features.append({"type": "Feature", "geometry": {"type": "Point", "coordinates": [round(tx.lon, 5), round(tx.lat, 5)]},
                             "properties": {"g": "text", "pf": i, "th": tx.threshold,
                                            "img": f"pft:{_css(tx.color)}:{tx.size}:{tx.text}", "off": [tx.dx, -tx.dy],
                                            "hover": tx.hover}})
    return {"type": "FeatureCollection", "features": features, "sheets": sheets}


def _ring_feature(ring: list[int], props: dict) -> dict:
    """A polygon from a bundled outline ring ([minx, miny, maxx, maxy, x0, y0, …] in 1/1000°)."""
    pts = [[ring[i] / 1000, ring[i + 1] / 1000] for i in range(4, len(ring) - 1, 2)]
    if pts and pts[0] != pts[-1]:
        pts.append(pts[0])
    return {"type": "Feature", "geometry": {"type": "Polygon", "coordinates": [pts]}, "properties": props}


def _polygon(poly: list[tuple[float, float]], props: dict) -> dict:
    ring = [[round(lon, 4), round(lat, 4)] for lat, lon in poly]
    if ring and ring[0] != ring[-1]:
        ring.append(ring[0])
    return {"type": "Feature", "properties": props, "geometry": {"type": "Polygon", "coordinates": [ring]}}


def _iso(when) -> str | None:
    return when.isoformat() if isinstance(when, datetime) else None
