"""Radar loop for the web page: the TUI's map pipeline (radar.py / api/radar.py), served as PNGs.

The browser asks for a view (center, span, pixel size) and gets back the frame
times; then it fetches each frame as an image and flips through them. Tiles,
basemaps, warnings and finished frames are cached, so several phones looking at
the same view cost one set of IEM requests.
"""

from __future__ import annotations

import asyncio
import io
import time
from collections import OrderedDict
from datetime import datetime

from PIL import Image

from .. import radar as R
from ..api import nws
from ..api import radar as AR
from ..api.http import FetchError
from ..hub import Hub

ERRORS = (FetchError, KeyError, TypeError, ValueError, OSError)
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
        states = tuple(sorted(R.states_in_view(view)))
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
