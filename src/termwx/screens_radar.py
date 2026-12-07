"""Radar page (m): an hour-long loop of the IEM NEXRAD mosaic over state and county
lines, nearby towns, storm-based NWS warnings and TFRs.

Drawn as kitty/sixel images when textual-image found terminal support at startup
(see __main__), otherwise with half-blocks. Data loads only while the page is open;
decoded tiles stay in `app.radar_tiles` so reopening is instant.
"""

from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timezone

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.screen import Screen
from textual.widgets import Footer, Static

from . import radar as R, render_radar as RR
from .api import nws, radar as AR
from .api.http import FetchError
from .render import DIM

FRAMES_EVERY = 300  # IEM publishes a new composite every 5 minutes
WARNINGS_EVERY = 120
TICK = 0.5  # seconds per frame
GRAPHICS_TICK = 0.8  # kitty/sixel: ~0.1–0.2 s to encode a 1400 px frame
HOLD_TICKS = 3  # linger on the newest frame before looping
MAX_IMAGE_W = 1400  # graphics mode: cap the pixel width we send to the terminal
ERRORS = (FetchError, KeyError, TypeError, ValueError, OSError)


def graphics_image_class(setting: str):
    """textual-image's widget class when the terminal can show real images, else None.

    Only looks at modules imported before the app started: textual-image has to
    probe the terminal before Textual takes it over, so importing it here is too late.
    """
    if setting == "off":
        return None
    widget = sys.modules.get("textual_image.widget")
    renderable = sys.modules.get("textual_image.renderable")
    if widget is None or renderable is None:
        return None
    if renderable.Image not in (renderable.TGPImage, renderable.SixelImage):
        return None
    return widget.Image


def cell_pixels() -> tuple[int, int]:
    term = sys.modules.get("textual_image._terminal")
    try:
        size = term.get_cell_size()
        return max(1, size.width), max(1, size.height)
    except Exception:  # noqa: BLE001 — any probe failure just means "assume 10×20"
        return 10, 20


class RadarScreen(Screen[None]):
    BINDINGS = [
        Binding("escape,m,q", "close", "Back"),
        Binding("plus,equals_sign", "zoom(1)", "Zoom in"),
        Binding("minus", "zoom(-1)", "Zoom out"),
        Binding("space", "play", "Play/pause"),
        Binding("comma", "step(-1)", "◂ frame", show=False),
        Binding("full_stop", "step(1)", "frame ▸", show=False),
        Binding("left,h", "pan(-1, 0)", "Pan", show=False),
        Binding("right,l", "pan(1, 0)", "Pan", show=False),
        Binding("up,k", "pan(0, -1)", "Pan", show=False),
        Binding("down,j", "pan(0, 1)", "Pan", show=False),
        Binding("c", "recenter", "Recenter"),
        Binding("b", "counties", "Counties"),
        Binding("r", "refresh", "Refresh"),
    ]

    def compose(self) -> ComposeResult:
        self._image_cls = graphics_image_class(self.app.config.radar.graphics)
        yield Static(id="radar-header")
        if self._image_cls is not None:
            yield self._image_cls(id="radar-map")
        else:
            yield Static(id="radar-map")
        yield Static(id="radar-foot")
        yield Footer()

    def on_mount(self) -> None:
        cfg = self.app.config.radar
        loc = self.app.location
        self.home = (loc.lat, loc.lon) if loc else None
        self.view: R.View | None = None
        self._center = self.home
        self._span = cfg.span_mi
        self.frames: list[datetime] = []
        self.radar_layers: dict[datetime, object] = {}  # frame time → radar layer for the current view
        self.index = 0
        self.playing = bool(self.app.config.animate)
        self.fetching = False
        self.stale = False
        self.error = ""
        self.warnings: list = []
        self._hold = 0
        self._places: list[R.Place] = []
        self._cell = (1.0, 2.0)  # output pixels per terminal cell
        self.set_interval(FRAMES_EVERY, lambda: self.load_frames())
        self.set_interval(WARNINGS_EVERY, lambda: self.load_warnings())
        self.set_interval(GRAPHICS_TICK if self.graphics else TICK, self._tick)
        self.call_after_refresh(self._layout)

    @property
    def graphics(self) -> bool:
        return self._image_cls is not None

    @property
    def covered(self) -> bool:
        return self.home is not None and R.in_coverage(*self.home)

    # ── geometry ────────────────────────────────────────────────────────────
    def _layout(self) -> None:
        """(Re)build the view for the map widget's current size; reload if it changed."""
        size = self.query_one("#radar-map").content_size
        cols, rows = max(1, size.width), max(1, size.height)
        if self.graphics:
            cw, ch = cell_pixels()
            w, h = cols * cw, rows * ch
            k = min(1.0, MAX_IMAGE_W / w)
            w, h = max(1, int(w * k)), max(1, int(h * k))
            self._cell = (w / cols, h / rows)
        else:
            w, h = cols, rows * 2
            self._cell = (1.0, 2.0)
        if self._center is None:
            self.draw()
            return
        view = R.View(self._center[0], self._center[1], self._span, w, h)
        if view == self.view:
            return
        old = self.view
        self.view = view
        self._places = R.pick_places(view, 14 if self.graphics else 10, *self._cell)
        if old is None or (old.lat, old.lon, old.span_mi) != (view.lat, view.lon, view.span_mi):
            self.load_warnings()
        self.radar_layers = {}
        self.draw()
        self.load_frames()

    def on_resize(self, event) -> None:
        if hasattr(self, "view"):
            self.call_after_refresh(self._layout)

    # ── data ────────────────────────────────────────────────────────────────
    @work(exclusive=True, group="radar")
    async def load_frames(self) -> None:
        view = self.view
        if view is None or not self.covered:
            return
        self.fetching = True
        self._draw_header()
        http, cache = self.app.http, self.app.radar_tiles
        try:
            latest, self.stale = await AR.fetch_latest(http)
            self.error = ""
        except ERRORS as e:
            self.error = f"radar unavailable: {e}"
            self.fetching = False
            self.draw()
            return
        times = R.frame_times(latest)
        z = R.tile_zoom(view)
        keys = R.tile_keys(view, z)
        sem = asyncio.Semaphore(AR.CONCURRENCY)

        async def one(when: datetime) -> None:
            tiles, failures = await AR.fetch_tiles(http, when, z, keys, cache, sem)
            if self.view != view or (keys and failures == len(keys)):
                return
            self.radar_layers[when] = R.radar_layer(tiles, view, z)
            self._set_frames([t for t in times if t in self.radar_layers])

        # Newest first so the current picture shows up right away; then the rest of the loop.
        await one(times[-1])
        await asyncio.gather(*(one(t) for t in times[:-1]))
        if self.view == view:
            self._set_frames([t for t in times if t in self.radar_layers])
            self.radar_layers = {t: self.radar_layers[t] for t in self.frames}
            if not self.frames:
                self.error = "radar unavailable: no frames could be loaded"
        self.fetching = False
        self.draw()

    def _set_frames(self, frames: list[datetime]) -> None:
        current = self.frames[self.index] if self.frames and self.index < len(self.frames) else None
        first = not self.frames
        self.frames = frames
        if first or current not in frames:
            self.index = len(frames) - 1
            self.draw()
        else:
            self.index = frames.index(current)

    @work(exclusive=True, group="radar-warn")
    async def load_warnings(self) -> None:
        if self.view is None or not self.covered:
            return
        try:
            self.warnings, _ = await nws.fetch_area_warnings(self.app.http, R.states_in_view(self.view))
        except ERRORS:
            return  # keep the last ones; the radar itself is what matters here
        self.draw()

    def _tfrs(self) -> list:
        return [t for t in (self.app.aviation.tfrs.data or []) if t.polygons]

    # ── drawing ─────────────────────────────────────────────────────────────
    def _tick(self) -> None:
        if not self.playing or len(self.frames) < 2:
            self._draw_header()
            return
        if self.index == len(self.frames) - 1:
            self._hold += 1
            if self._hold < HOLD_TICKS:
                return
            self._hold = 0
            self.index = 0
        else:
            self.index += 1
        self.draw()

    def _draw_header(self) -> None:
        loc = self.app.location
        frame = self.frames[self.index] if self.frames else None
        self.query_one("#radar-header", Static).update(RR.header(
            loc.label if loc else "", frame, self.index, len(self.frames), datetime.now(timezone.utc),
            self._span, self.app.config.units, self.playing, self.fetching, self.stale, self.error,
            loc.timezone if loc else ""))

    def draw(self) -> None:
        if not hasattr(self, "frames"):
            return
        self._draw_header()
        loc = self.app.location
        mapw = self.query_one("#radar-map")
        foot = self.query_one("#radar-foot", Static)
        if loc is None:
            self._show_text(mapw, Text("Waiting for a location…", style=DIM))
            return
        if not self.covered:
            self._show_text(mapw, RR.coverage_message(loc.label))
            foot.update("")
            return
        view = self.view
        if view is None:
            return
        tfrs = [t for t in self._tfrs() if R.touches_view(t.polygons, view)]
        warnings = [w for w in self.warnings if R.touches_view(w.polygons, view)]
        foot.update(RR.legend(warnings, len(tfrs), self.graphics))
        layer = self.radar_layers.get(self.frames[self.index]) if self.frames else None
        base = R.basemap(view, self.app.config.radar.counties)
        if self.graphics:
            font_px = int(self._cell[1] * 0.7)
            mapw.image = R.compose(base, layer, view, warnings, tfrs, self.home, self._places, font_px)
        else:
            img = R.compose(base, layer, view, warnings, tfrs)
            home_px = view.to_px(*self.home) if self.home else None
            cols, rows = view.width, view.height // 2
            mapw.update(RR.HalfBlock(img, RR.overlays(self._places, home_px, cols, rows)))

    def _show_text(self, mapw, text: Text) -> None:
        if self.graphics:
            mapw.image = None
            self.query_one("#radar-foot", Static).update(text)
        else:
            mapw.update(text)

    # ── actions ─────────────────────────────────────────────────────────────
    def action_zoom(self, step: int) -> None:
        span = R.zoom_span(self._span, step)
        if span == self._span:
            return
        self._span = span
        self.app.config.radar.span_mi = float(span)
        self.app._save()
        self._layout()

    def action_pan(self, dx: int, dy: int) -> None:
        if self.view is None:
            return
        v = self.view.panned(dx * 0.25, dy * 0.25)
        self._center = (v.lat, v.lon)
        self._layout()

    def action_recenter(self) -> None:
        if self.home and self._center != self.home:
            self._center = self.home
            self._layout()

    def action_play(self) -> None:
        self.playing = not self.playing
        self._hold = 0
        self._draw_header()

    def action_step(self, step: int) -> None:
        if not self.frames:
            return
        self.playing = False
        self.index = max(0, min(len(self.frames) - 1, self.index + step))
        self.draw()

    def action_counties(self) -> None:
        cfg = self.app.config.radar
        cfg.counties = not cfg.counties
        self.app._save()
        self.draw()

    def action_refresh(self) -> None:
        self.load_frames()
        self.load_warnings()

    def action_close(self) -> None:
        self.dismiss(None)
