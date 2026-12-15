"""Radar page (m): an hour-long loop from the nearest (or a chosen) radar site's
Level 3 products (WSR-88D or TDWR), with the IEM national mosaic filling in beyond the site's range,
over state and county lines, nearby towns, storm-based NWS warnings and TFRs.

Drawn as kitty/sixel images when textual-image found terminal support at startup
(see __main__), otherwise with half-blocks. Data loads only while the page is open;
decoded scans and tiles stay on the app so reopening is instant.
"""

from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timezone

from PIL import Image, ImageChops
from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen, Screen
from textual.widgets import Footer, OptionList, Static
from textual.widgets.option_list import Option

from . import radar as R, render_radar as RR
from . import overlays as O
from . import placefile as PF
from .config import MAX_PLACEFILES, PlacefileSetting, placefile_url_ok
from .api import level3 as A3, nws, radar as AR
from .api.http import FetchError
from .nexrad import products as P, resample as RS, sites as S, storms as ST
from .nexrad.level3 import Scan
from .render import ACCENT, DIM

FRAMES_EVERY = 240  # sites scan every ~4–6 min; IEM's mosaic every 5
WARNINGS_EVERY = 120
PLACEFILES_EVERY = 15  # how often to look; each placefile is refetched on its own Refresh
TICK = 0.5  # seconds per frame
GRAPHICS_TICK = 0.8  # kitty/sixel: ~0.1–0.2 s to encode a 1400 px frame
HOLD_TICKS = 3  # linger on the newest frame before looping
MAX_IMAGE_W = 1400  # graphics mode: cap the pixel width we send to the terminal
SITE_REACH_KM = 460  # how far from a site its data can be of any use
SITE_CHOICES = 25  # sites offered in the picker, nearest first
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


class ChoiceScreen(ModalScreen[str | None]):
    """A small list picker: returns the chosen option's id, or None."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, title: str, options: list[tuple[str, Text]], current: str | None = None):
        super().__init__()
        self.title_text = title
        self.options = options
        self.current = current

    def compose(self) -> ComposeResult:
        with Vertical(id="choice-box"):
            yield Static(f"[b]{self.title_text}[/b]", id="choice-title")
            yield OptionList(*(Option(label, id=oid) for oid, label in self.options), id="choice-options")
            yield Static("[dim]↑↓ choose · enter select · esc cancel[/dim]", id="choice-hint")

    def on_mount(self) -> None:
        ol = self.query_one(OptionList)
        ids = [oid for oid, _ in self.options]
        ol.highlighted = ids.index(self.current) if self.current in ids else 0
        ol.focus()

    @on(OptionList.OptionSelected)
    def _picked(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option.id)

    def action_cancel(self) -> None:
        self.dismiss(None)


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
        Binding("p", "pick_product", "Product"),
        Binding("left_square_bracket", "tilt(-1)", "Tilt ▾", show=False),
        Binding("right_square_bracket", "tilt(1)", "Tilt ▴", show=False),
        Binding("s", "pick_site", "Site"),
        Binding("i", "inspect", "Inspect"),
        Binding("c", "recenter", "Recenter"),
        Binding("b", "counties", "Counties"),
        Binding("t", "markers", "Storms"),
        Binding("o", "pick_layers", "Layers"),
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
        self.site = S.resolve(cfg.site, *self.home) if self.home else None
        if self.site is not None and self.home and self.site.distance_km(*self.home) > SITE_REACH_KM:
            self.site = None  # e.g. overseas: no NEXRAD anywhere near
        self._pick_product()
        self.frames: list[datetime] = []
        self.scans: dict[datetime, Scan] = {}  # frame time → single-site scan
        self.markers: dict[datetime, ST.Markers] = {}  # frame time → the radar's storm markers
        self.mosaic: dict[datetime, Image.Image] = {}  # IEM frame time → mosaic layer for the current view
        self.radar_layers: dict[datetime, Image.Image | None] = {}  # composed per frame, for the current view
        self.index = 0
        self.playing = bool(self.app.config.animate)
        self.fetching = False
        self.stale = False
        self.error = ""
        self.warnings: list = []
        self.overlays = O.Overlays()
        self.placefiles: list = []  # api.placefiles.Loaded, enabled ones only
        self.cursor: tuple[float, float] | None = None
        self._hold = 0
        self._places: list[R.Place] = []
        self._cell = (1.0, 2.0)  # output pixels per terminal cell
        self.set_interval(FRAMES_EVERY, lambda: self.load_frames())
        self.set_interval(WARNINGS_EVERY, lambda: self.load_warnings())
        self.set_interval(PLACEFILES_EVERY, lambda: self.load_placefiles())
        self.set_interval(GRAPHICS_TICK if self.graphics else TICK, self._tick)
        self.call_after_refresh(self._layout)

    @property
    def graphics(self) -> bool:
        return self._image_cls is not None

    @property
    def covered(self) -> bool:
        return self.home is not None and (self.site is not None or R.in_coverage(*self.home))

    @property
    def scan_cache(self) -> A3.ScanCache:
        cache = getattr(self.app, "radar_scans", None)
        if cache is None:
            cache = self.app.radar_scans = A3.ScanCache()
        return cache

    def current_scan(self) -> Scan | None:
        return self.scans.get(self.frames[self.index]) if self.frames else None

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
        if old is None:
            self.load_placefiles()
        self.mosaic = {}
        self.radar_layers = {}
        if self.cursor is not None and not self._in_view(self.cursor):
            self.cursor = (view.lat, view.lon)
        self.draw()
        self.load_frames()

    def on_resize(self, event) -> None:
        if hasattr(self, "view"):
            self.call_after_refresh(self._layout)

    def _in_view(self, point: tuple[float, float]) -> bool:
        if self.view is None:
            return False
        x, y = self.view.to_px(*point)
        return 0 <= x < self.view.width and 0 <= y < self.view.height

    # ── data ────────────────────────────────────────────────────────────────
    @work(exclusive=True, group="radar")
    async def load_frames(self) -> None:
        view = self.view
        if view is None or not self.covered:
            return
        want = (self.site, self.product, self.tilt)
        self.fetching = True
        self._draw_header()
        http = self.app.http
        scans: list[tuple[str, Scan]] = []
        site_failed = False
        if self.site is not None:
            scans, failed = await A3.load_loop(http, self.site, self.product, self.tilt, self.scan_cache)
            site_failed = not scans and failed > 0
        if self.view != view or (self.site, self.product, self.tilt) != want:
            return
        if scans:
            self.scans = {s.time: s for _, s in scans}
            self.radar_layers = {}
            self.error = ""
            self._set_frames(sorted(self.scans))
            self.draw()
            if self.app.config.radar.markers:
                markers = await A3.load_markers(http, self.site, sorted(self.scans), self.scan_cache)
                if self.view != view or (self.site, self.product, self.tilt) != want:
                    return
                self.markers = markers
        elif self.site is not None:
            self.scans, self.markers = {}, {}

        newest = scans[-1][1] if scans else None
        mosaic_ok = R.in_coverage(view.lat, view.lon) or R.in_coverage(*self.home)
        if mosaic_ok and self.product.reflectivity and (newest is None or RS.extends_past(newest, view)):
            await self._load_mosaic(view, want)
        elif not scans:
            self.mosaic = {}

        if self.view == view and not self.frames:
            self.error = (f"radar unavailable: no {self.product.name.lower()} from {self.site.id}"
                          if site_failed and self.site else "radar unavailable: no frames could be loaded")
        self.fetching = False
        self.draw()

    async def _load_mosaic(self, view: R.View, want: tuple) -> None:
        http, cache = self.app.http, self.app.radar_tiles
        try:
            latest, self.stale = await AR.fetch_latest(http)
        except ERRORS as e:
            if not self.scans:
                self.error = f"radar unavailable: {e}"
            return
        times = R.frame_times(latest)
        z = R.tile_zoom(view)
        keys = R.tile_keys(view, z)
        sem = asyncio.Semaphore(AR.CONCURRENCY)

        async def one(when: datetime) -> None:
            tiles, failures = await AR.fetch_tiles(http, when, z, keys, cache, sem)
            if self.view != view or (keys and failures == len(keys)):
                return
            self.mosaic[when] = R.radar_layer(tiles, view, z)
            if self.scans:
                self.radar_layers = {}  # recompose with the mosaic behind the site
            else:
                self._set_frames(sorted(self.mosaic))

        # Newest first so the current picture shows up right away; then the rest of the loop.
        await one(times[-1])
        await asyncio.gather(*(one(t) for t in times[:-1]))
        if self.view == view and (self.site, self.product, self.tilt) == want:
            self.mosaic = {t: self.mosaic[t] for t in times if t in self.mosaic}
            if not self.scans:
                self._set_frames(sorted(self.mosaic))
            self.radar_layers = {}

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
        layers = self.app.config.radar.layers
        if "warnings" in layers or "watches" in layers:
            try:
                self.warnings, _ = await nws.fetch_area_warnings(self.app.http, R.states_in_view(self.view))
            except ERRORS:
                pass  # keep the last ones; the radar itself is what matters here
        self.overlays = await self.app.radar_overlays.get(self.app.http, layers)
        self.draw()


    @work(exclusive=True, group="radar-placefiles")
    async def load_placefiles(self) -> None:
        urls = [p.url for p in self.app.config.radar.placefiles if p.enabled]
        if not urls and not self.placefiles:
            return
        before = [(id(x.placefile), x.error) for x in self.placefiles]
        self.placefiles = await self.app.radar_placefiles.get(self.app.http, urls)
        if [(id(x.placefile), x.error) for x in self.placefiles] != before:
            self.draw()

    def _pf_layers(self) -> list:
        return [(x.placefile, x.sheets) for x in self.placefiles if x.placefile]

    def _tfrs(self) -> list:
        if "tfrs" not in self.app.config.radar.layers:
            return []
        return [t for t in (self.app.aviation.tfrs.data or []) if t.polygons]

    def _shown_warnings(self, view: R.View) -> list:
        layers = self.app.config.radar.layers
        out = []
        for w in self.warnings:
            if R.is_watch(w):
                if "watches" in layers:
                    out.append(w)
            elif "warnings" in layers and R.touches_view(w.polygons, view):
                out.append(w)
        return out

    # ── drawing ─────────────────────────────────────────────────────────────
    def _mosaic_for(self, when: datetime) -> Image.Image | None:
        """The newest mosaic frame at or before `when` (or the oldest one)."""
        if not self.mosaic:
            return None
        before = [t for t in self.mosaic if t <= when]
        return self.mosaic[max(before) if before else min(self.mosaic)]

    def layer(self, when: datetime) -> Image.Image | None:
        """The radar layer for one frame: the site scan, with the mosaic beyond its range."""
        if when in self.radar_layers:
            return self.radar_layers[when]
        view, scan = self.view, self.scans.get(when)
        mosaic = self._mosaic_for(when)
        if scan is None or view is None:
            out = self.mosaic.get(when) if not self.scans else None
        else:
            out = RS.render(scan, view, self.product)
            if mosaic is not None:
                behind = mosaic.copy()
                behind.putalpha(ImageChops.darker(behind.getchannel("A"), RS.outside(scan, view)))
                behind.alpha_composite(out)
                out = behind
        self.radar_layers[when] = out
        return out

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

    def _source(self) -> str:
        return RR.source_text(self.site, self.product, self.current_scan()) if self.scans else ""

    def _draw_header(self) -> None:
        loc = self.app.location
        frame = self.frames[self.index] if self.frames else None
        self.query_one("#radar-header", Static).update(RR.header(
            loc.label if loc else "", frame, self.index, len(self.frames), datetime.now(timezone.utc),
            self._span, self.app.config.units, self.playing, self.fetching, self.stale, self.error,
            loc.timezone if loc else "", source=self._source()))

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
        warnings = self._shown_warnings(view)
        overlays = self.overlays
        pfs = self._pf_layers()
        single = bool(self.scans)
        units = self.app.config.units
        frame = self.frames[self.index] if self.frames else None
        markers = self.markers.get(frame) if single and frame and self.app.config.radar.markers else None
        if self.cursor is not None:
            scan = self.current_scan()
            value = RS.sample(scan, *self.cursor) if scan is not None else None
            foot.update(RR.sample_text(self.cursor, value, self.product if single else None,
                                       self.site if single else None, units, markers,
                                       O.describe(self.cursor, overlays, warnings)
                                       + PF.hover_near([pf for pf, _ in pfs], *self.cursor, view.span_mi,
                                                       max(3.0, view.span_mi * 1.609 * 0.02))))
        else:
            foot.update(RR.legend(warnings, len(tfrs), self.graphics, self.product if single else None,
                                  units, self.site if single else None, markers, overlays.in_view(view.bounds()),
                                  self.placefiles))
        layer = self.layer(self.frames[self.index]) if self.frames else None
        base = R.basemap(view, self.app.config.radar.counties)
        if self.graphics:
            font_px = int(self._cell[1] * 0.7)
            mapw.image = R.compose(base, layer, view, warnings, tfrs, self.home, self._places, font_px, self.cursor,
                                   markers, overlays, pfs)
        else:
            img = R.compose(base, layer, view, warnings, tfrs, markers=markers, overlays=overlays, placefiles=pfs)
            home_px = view.to_px(*self.home) if self.home else None
            cursor_px = view.to_px(*self.cursor) if self.cursor else None
            cols, rows = view.width, view.height // 2
            mapw.update(RR.HalfBlock(img, RR.overlays(self._places, home_px, cols, rows, cursor_px=cursor_px,
                                                      marks=RR.placefile_glyphs(pfs, view)
                                                      + RR.report_glyphs(overlays, view)
                                                      + RR.marker_glyphs(markers, view))))

    def _show_text(self, mapw, text: Text) -> None:
        if self.graphics:
            mapw.image = None
            self.query_one("#radar-foot", Static).update(text)
        else:
            mapw.update(text)

    # ── selection ───────────────────────────────────────────────────────────
    def _reload(self) -> None:
        """Product, tilt or site changed: drop what's shown and fetch again."""
        self.frames, self.scans, self.mosaic, self.radar_layers = [], {}, {}, {}
        self.markers = {}
        self.index = 0
        self.error = ""
        self.draw()
        self.load_frames()

    def action_pick_product(self) -> None:
        options = []
        for p in P.for_site(self.site):
            label = Text()
            label.append(p.name, style="bold")
            label.append(f"  {P.display(p, 0.0, self.app.config.units)[1]}", style=DIM)
            options.append((p.key, label))
        self.app.push_screen(ChoiceScreen("Radar product", options, self.product.key), self._product_chosen)

    def _product_chosen(self, key: str | None) -> None:
        if not key or key == self.app.config.radar.product:
            return
        self.product = P.get(key)
        self.tilt = min(self.tilt, self.product.tilts_for(self.site) - 1)
        cfg = self.app.config.radar
        cfg.product, cfg.tilt = self.product.key, self.tilt
        self.app._save()
        self._reload()

    def action_tilt(self, step: int) -> None:
        tilts = self.product.tilts_for(self.site)
        tilt = max(0, min(tilts - 1, self.tilt + step))
        if tilt == self.tilt:
            self.notify(f"{self.product.name} has tilts 1–{tilts} here", timeout=2)
            return
        self.tilt = tilt
        self.app.config.radar.tilt = tilt
        self.app._save()
        self._reload()

    def action_pick_site(self) -> None:
        if not self.home:
            return
        options = []
        auto = S.nearest(*self.home)
        label = Text()
        label.append("⌖ Nearest to you", style="#9be15d")
        label.append(f"  {auto.id} {auto.name}", style=DIM)
        options.append(("auto", label))
        for site, km in S.by_distance(*self.home)[:SITE_CHOICES]:
            label = Text()
            label.append(site.id, style=f"bold {ACCENT}")
            label.append(f"  {site.name}, {site.st}")
            if site.tdwr:
                label.append("  TDWR", style="#e8a33d")
            dist = f"{km:.0f} km" if self.app.config.units == "metric" else f"{km / S.KM_PER_MI:.0f} mi"
            label.append(f"  {dist}", style=DIM)
            options.append((site.id, label))
        current = "auto" if self.app.config.radar.site == "auto" else (self.site.id if self.site else None)
        self.app.push_screen(ChoiceScreen("Radar site", options, current), self._site_chosen)

    def _site_chosen(self, choice: str | None) -> None:
        if not choice or not self.home:
            return
        cfg = self.app.config.radar
        site = S.resolve(choice, *self.home)
        if choice == cfg.site and site == self.site:
            return
        cfg.site = choice
        self.app._save()
        self.site = site
        self._pick_product()
        if self.view is not None and not self._near(site):
            self._center = (site.lat, site.lon)  # jump to the radar if it's off screen
            self._layout()
        self._reload()

    def _pick_product(self) -> None:
        """The configured product and tilt as this site makes them (a TDWR has no dual-pol, 3 tilts)."""
        cfg = self.app.config.radar
        self.product = P.pick(cfg.product, self.site)
        self.tilt = max(0, min(cfg.tilt, self.product.tilts_for(self.site) - 1))

    def _near(self, site: S.Site) -> bool:
        return self.view is not None and site.distance_km(self.view.lat, self.view.lon) < SITE_REACH_KM / 2

    def action_inspect(self) -> None:
        if self.view is None:
            return
        self.cursor = None if self.cursor is not None else (self.view.lat, self.view.lon)
        self.playing = False if self.cursor is not None else self.playing
        self.draw()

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
        if self.cursor is not None:  # inspecting: the arrows move the cursor one cell
            x, y = self.view.to_px(*self.cursor)
            x = max(0.0, min(self.view.width - 1.0, x + dx * self._cell[0]))
            y = max(0.0, min(self.view.height - 1.0, y + dy * self._cell[1]))
            self.cursor = self.view.to_latlon(x, y)
            self.draw()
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

    def action_markers(self) -> None:
        cfg = self.app.config.radar
        cfg.markers = not cfg.markers
        self.app._save()
        self.notify("storm markers on" if cfg.markers else "storm markers off", timeout=2)
        if cfg.markers and not self.markers:
            self.load_frames()
        self.draw()

    def action_pick_layers(self) -> None:
        on = self.app.config.radar.layers
        options = []
        for key, name in O.LAYERS.items():
            label = Text()
            label.append("■ " if key in on else "□ ", style=f"bold {ACCENT}" if key in on else DIM)
            label.append(name, style="bold" if key in on else DIM)
            options.append((key, label))
        feed = self.app.radar_placefiles
        for i, pf in enumerate(self.app.config.radar.placefiles):
            got = feed.loaded(pf.url)
            label = Text()
            label.append("■ " if pf.enabled else "□ ", style=f"bold {ACCENT}" if pf.enabled else DIM)
            label.append(got.title if got else pf.url.split("://", 1)[-1][:60], style="bold" if pf.enabled else DIM)
            label.append("  placefile", style=DIM)
            if got and got.error:
                label.append(f"  ⚠ {got.error[:40]}", style="yellow")
            options.append((f"pf:{i}", label))
        if len(self.app.config.radar.placefiles) < MAX_PLACEFILES:
            options.append(("pf-add", Text("+ add a placefile URL…", style=ACCENT)))
        if self.app.config.radar.placefiles:
            options.append(("pf-remove", Text("− remove a placefile…", style=DIM)))
        self.app.push_screen(ChoiceScreen("Map layers (enter toggles)", options, None), self._layer_toggled)

    def _layer_toggled(self, key: str | None) -> None:
        if not key:
            return
        cfg = self.app.config.radar
        if key == "pf-add":
            from .screens_aviation import PromptScreen

            self.app.push_screen(PromptScreen("Add a GRLevelX placefile", "https://…",
                                              "the URL you'd give GR2Analyst or Supercell Wx · enter adds · esc cancels"),
                                 self._placefile_added)
            return
        if key == "pf-remove":
            options = [(str(i), Text(self._pf_name(p))) for i, p in enumerate(cfg.placefiles)]
            self.app.push_screen(ChoiceScreen("Remove which placefile?", options, None), self._placefile_removed)
            return
        if key.startswith("pf:"):
            pf = cfg.placefiles[int(key[3:])]
            pf.enabled = not pf.enabled
            self.app._save()
            if not pf.enabled:
                self.placefiles = [x for x in self.placefiles if x.url != pf.url]
            self.load_placefiles()
            self.draw()
            return
        cfg.layers = [k for k in O.LAYERS if (k in cfg.layers) != (k == key)]
        self.app._save()
        self.load_warnings()
        self.draw()

    def _pf_name(self, pf: PlacefileSetting) -> str:
        got = self.app.radar_placefiles.loaded(pf.url)
        return got.title if got else pf.url.split("://", 1)[-1][:60]

    def _placefile_added(self, url: str | None) -> None:
        cfg = self.app.config.radar
        if not url:
            return
        if not placefile_url_ok(url):
            self.notify("A placefile URL starts with http:// or https://", severity="warning")
            return
        if any(p.url == url for p in cfg.placefiles):
            self.notify("That placefile is already on the list")
            return
        cfg.placefiles.append(PlacefileSetting(url))
        self.app._save()
        self.notify("Placefile added; fetching…")
        self.load_placefiles()

    def _placefile_removed(self, key: str | None) -> None:
        cfg = self.app.config.radar
        if key is None:
            return
        gone = cfg.placefiles.pop(int(key))
        self.app._save()
        self.placefiles = [x for x in self.placefiles if x.url != gone.url]
        self.notify(f"Removed {self._pf_name(gone)}")
        self.draw()

    def action_refresh(self) -> None:
        self.load_frames()
        self.load_warnings()
        self.load_placefiles()

    def action_close(self) -> None:
        if self.cursor is not None:
            self.cursor = None
            self.draw()
            return
        self.dismiss(None)
