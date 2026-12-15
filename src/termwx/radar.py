"""Radar page logic: Web Mercator view math, the bundled basemap, and compositing
IEM NEXRAD tiles, warning polygons and TFR outlines into one Pillow image.

Kept free of Textual and networking so it can be tested on its own; the tiles
come from api/radar.py and the screen lives in screens_radar.py.
"""

from __future__ import annotations

import gzip
import json
import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import cache, lru_cache
from importlib.resources import files

from PIL import Image, ImageChops, ImageDraw, ImageFont

TILE = 256
EARTH_M = 40075016.686  # equatorial circumference
MILE_M = 1609.344
SPANS_MI = (600, 300, 150, 75, 40)  # width of the view, widest first
DEFAULT_SPAN = 150
MIN_Z, MAX_Z = 3, 9  # N0Q is ~0.005°; zooming tiles past z9 only magnifies pixels
MAX_TILES = 60
FRAMES = 12
FRAME_STEP = timedelta(minutes=5)

BG = (13, 17, 23, 255)  # #0d1117, the app's panel background
COUNTY = (33, 38, 45, 255)  # #21262d
COUNTY_DIM = (24, 29, 36, 255)  # half-block cells are big; keep the grid quiet
COUNTY_MAX_SPAN = {False: 150, True: 300}  # widest view that still draws counties, by graphics mode
STATE = (110, 118, 129, 255)  # #6e7681
LABEL = (201, 209, 217, 255)
MARKER = (255, 255, 255, 255)
CURSOR = (255, 214, 10, 255)  # the sample cursor (i on the radar page)
TFR = (191, 90, 242, 255)  # magenta
# storm markers (nexrad.storms)
TRACK = (230, 237, 243, 255)
FORECAST = (160, 220, 255, 255)
MESO = (255, 214, 10, 255)
MESO_WEAK = (170, 150, 60, 255)
HAIL = (255, 59, 48, 255)
HAIL_BIG = (230, 60, 230, 255)
HAIL_SMALL = (52, 199, 89, 255)
TVS = (255, 40, 40, 255)
WARNING_COLORS = {
    "Tornado Warning": (255, 45, 85),
    "Severe Thunderstorm Warning": (255, 214, 10),
    "Flash Flood Warning": (48, 209, 88),
    "Special Marine Warning": (255, 159, 10),
    "Snow Squall Warning": (100, 210, 255),
    "Extreme Wind Warning": (255, 55, 255),
    "Dust Storm Warning": (210, 180, 140),
    "Flood Warning": (0, 160, 80),
    # watches (drawn as shaded counties, not outlines): NWS's standard colors
    "Tornado Watch": (255, 255, 0),
    "Severe Thunderstorm Watch": (219, 112, 147),
}
WATCH_FILL_ALPHA = 56
OTHER_WARNING = (139, 148, 158)

# IEM's N0Q colormap: palette index i is (i / 2 - 32) dBZ. Tiles use exactly these colors,
# which lets us map pixels back to reflectivity and hide the weak stuff.
N0Q_PALETTE = bytes.fromhex(
    "00000085718f85728f86738d87758b87768b887789897987897a878a7b858b7d848b7e848c7f828d81808d82808e837e"
    "8f847c8f857c90877b918879918979928b77938d759691539894579b975b9d9a60a09d64a3a068a5a36da8a671aaa976"
    "adac7ab0af7eb2b283b7b88cbabb90bdbe94bfc199c2c49dc4c7a2c7caa6cacdaaccd0afd2d4b4cfd2b4c9ccb4c6c9b4"
    "c3c7b4c0c4b4bdc1b4b9beb4b6bbb4b3b9b4b0b6b4adb3b4aab0b4a4abb4a0a8b49da5b49aa2b497a0b4949db4919ab4"
    "949bb59098b48c95b38892b2808cb07c89af7886ae7483ac7080ab6c7daa6779a96376a85f73a75b70a6576da44f67a2"
    "4b64a14761a0435e9f415b9e4361a24568a6486faa4a76ae4d7db24f84b6518bbb5699c3599fc75ba6cb5eadcf60b4d4"
    "62bbd865c2dc67c9e06ad0e46fd6e868d6d759d6b352d6a24bd69043d67e3cd66d35d65b11d51811d11710cd1710c816"
    "10c4160fbc150fb7140eb3140eaf130eab130da6120da2120d9e110c99110c95100c91100b880f0b840e0a800e0a7c0d"
    "0a770d09730c096f0c096b0b08660b08620a095e09327308467d085b88076f9207849d0698a806adb205c1bd05d6c704"
    "ead204ffe200ffd800ffd300ffce00ffc900ffc400ffc000ffbb00ffb600ffb100ffac00ffa700ffa200ff9900ff9400"
    "ff8f00ff8a00ff8500ff8000ff0000f80000f10000ea0000e30000d50000cd0000c60000bf0000b80000b10000aa0000"
    "a300009b00009400008d00007f0000780000710000fffffffff5ffffeaffffdfffffd4ffffc9ffffbeffffb3ffff9dff"
    "ff92ffff75fffc6bfdf960faf656f7f34bf4f040f1ed36efea2bece720e9e10be3b200ffac00fca400f79b00f49300ef"
    "8800ea8300e87900e27200dd6900db05ecf005ebf005eaf005dde005dce005dbe005cdd005ccd004bdc004bcc004bbc0"
    "04aeb004adb0049ea0049da0049ca0038e90038d90038c90037e80037d80036f70036e70036d70025f60025e60024f50"
    "024e50024d50023f40023e40023d40013030012f30012020011f20011e203a67b53a66b53a65b53a64b53a63b53a62b5"
)
MIN_DBZ = 10.0  # below this it's mostly clear-air return, clutter and bugs
LEGEND_DBZ = (10, 20, 30, 40, 50, 60, 70)


def dbz_color(dbz: float) -> str:
    i = max(0, min(255, round((dbz + 32) * 2)))
    return "#" + N0Q_PALETTE[i * 3 : i * 3 + 3].hex()


@cache
def _palette_image() -> Image.Image:
    img = Image.new("P", (1, 1))
    img.putpalette(N0Q_PALETTE)
    return img


def clean_tile(tile: Image.Image, min_dbz: float = MIN_DBZ) -> Image.Image:
    """Make pixels weaker than min_dbz transparent (done once per tile, before caching)."""
    tile = tile.convert("RGBA")
    idx = tile.convert("RGB").quantize(palette=_palette_image(), dither=Image.Dither.NONE)
    cut = max(0, min(256, math.ceil((min_dbz + 32) * 2)))
    keep = idx.point([0] * cut + [255] * (256 - cut), "L")
    tile.putalpha(ImageChops.darker(tile.getchannel("A"), keep))
    return tile


# The IEM USCOMP mosaic covers the lower 48 (with some reach into Canada and Mexico).
COVERAGE = (-127.0, 22.0, -64.0, 51.0)  # lon0, lat0, lon1, lat1


def in_coverage(lat: float, lon: float) -> bool:
    return COVERAGE[0] <= lon <= COVERAGE[2] and COVERAGE[1] <= lat <= COVERAGE[3]


# ── Web Mercator ─────────────────────────────────────────────────────────────
def world_xy(lat: float, lon: float) -> tuple[float, float]:
    """Position in zoom-0 world pixels (0–256 on each axis)."""
    lat = max(-85.05, min(85.05, lat))
    s = math.sin(math.radians(lat))
    return (lon + 180.0) / 360.0 * TILE, (0.5 - math.log((1 + s) / (1 - s)) / (4 * math.pi)) * TILE


def world_latlon(x: float, y: float) -> tuple[float, float]:
    lon = x / TILE * 360.0 - 180.0
    lat = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / TILE))))
    return lat, lon


@dataclass(frozen=True)
class View:
    lat: float
    lon: float
    span_mi: float
    width: int  # output pixels
    height: int

    @property
    def scale(self) -> float:
        """Output pixels per zoom-0 world pixel."""
        m_per_world_px = EARTH_M * math.cos(math.radians(self.lat)) / TILE
        return self.width / (self.span_mi * MILE_M / m_per_world_px)

    @property
    def center(self) -> tuple[float, float]:
        return world_xy(self.lat, self.lon)

    def to_px(self, lat: float, lon: float) -> tuple[float, float]:
        cx, cy = self.center
        x, y = world_xy(lat, lon)
        s = self.scale
        return (x - cx) * s + self.width / 2, (y - cy) * s + self.height / 2

    def to_latlon(self, x: float, y: float) -> tuple[float, float]:
        """The inverse of to_px: output pixel → (lat, lon)."""
        cx, cy = self.center
        s = self.scale
        return world_latlon(cx + (x - self.width / 2) / s, cy + (y - self.height / 2) / s)

    def bounds(self) -> tuple[float, float, float, float]:
        """(west, south, east, north) in degrees."""
        cx, cy = self.center
        hw, hh = self.width / 2 / self.scale, self.height / 2 / self.scale
        north, west = world_latlon(cx - hw, cy - hh)
        south, east = world_latlon(cx + hw, cy + hh)
        return west, south, east, north

    def panned(self, dx: float, dy: float) -> View:
        """Move by a fraction of the view (dx=0.25 is a quarter of the width east)."""
        cx, cy = self.center
        s = self.scale
        lat, lon = world_latlon(cx + dx * self.width / s, cy + dy * self.height / s)
        return View(lat, lon, self.span_mi, self.width, self.height)

    def sized(self, width: int, height: int) -> View:
        return View(self.lat, self.lon, self.span_mi, max(1, width), max(1, height))

    def spanned(self, span_mi: float) -> View:
        return View(self.lat, self.lon, span_mi, self.width, self.height)


def zoom_span(span: float, step: int) -> float:
    """Next span in SPANS_MI (step=+1 zooms in)."""
    i = min(range(len(SPANS_MI)), key=lambda k: abs(SPANS_MI[k] - span))
    return SPANS_MI[max(0, min(len(SPANS_MI) - 1, i + step))]


def tile_zoom(view: View) -> int:
    """The tile zoom at least as detailed as the output, within MIN_Z–MAX_Z and MAX_TILES."""
    z = max(MIN_Z, min(MAX_Z, math.ceil(math.log2(max(view.scale, 1e-9)))))
    while z > MIN_Z and len(tile_keys(view, z)) > MAX_TILES:
        z -= 1
    return z


def _px_box(view: View, z: int) -> tuple[float, float, float, float]:
    """The view's corners in zoom-z world pixels."""
    cx, cy = view.center
    k = 2**z
    hw, hh = view.width / 2 / view.scale, view.height / 2 / view.scale
    return (cx - hw) * k, (cy - hh) * k, (cx + hw) * k, (cy + hh) * k


def tile_keys(view: View, z: int) -> list[tuple[int, int]]:
    x0, y0, x1, y1 = _px_box(view, z)
    n = 2**z
    xs = range(math.floor(x0 / TILE), math.floor((x1 - 1e-9) / TILE) + 1)
    ys = range(max(0, math.floor(y0 / TILE)), min(n - 1, math.floor((y1 - 1e-9) / TILE)) + 1)
    return [(x % n, y) for y in ys for x in xs]


def radar_layer(tiles: dict[tuple[int, int], Image.Image | None], view: View, z: int) -> Image.Image:
    """Stitch zoom-z tiles and resample them onto the view. Missing tiles stay transparent."""
    x0, y0, x1, y1 = _px_box(view, z)
    tx0, ty0 = math.floor(x0 / TILE), math.floor(y0 / TILE)
    tx1, ty1 = math.floor((x1 - 1e-9) / TILE), math.floor((y1 - 1e-9) / TILE)
    n = 2**z
    mosaic = Image.new("RGBA", ((tx1 - tx0 + 1) * TILE, (ty1 - ty0 + 1) * TILE), (0, 0, 0, 0))
    for ty in range(ty0, ty1 + 1):
        for tx in range(tx0, tx1 + 1):
            tile = tiles.get((tx % n, ty)) if 0 <= ty < n else None
            if tile is not None:
                mosaic.paste(tile.convert("RGBA"), ((tx - tx0) * TILE, (ty - ty0) * TILE))
    box = (x0 - tx0 * TILE, y0 - ty0 * TILE, x1 - tx0 * TILE, y1 - ty0 * TILE)
    upscale = view.width > box[2] - box[0]
    resample = Image.Resampling.NEAREST if upscale else Image.Resampling.BOX
    return mosaic.resize((view.width, view.height), resample, box=box)


def frame_times(latest: datetime, n: int = FRAMES, step: timedelta = FRAME_STEP) -> list[datetime]:
    """The last n frame times, oldest first, ending at the newest one."""
    return [latest - step * i for i in range(n - 1, -1, -1)]


# ── bundled basemap ──────────────────────────────────────────────────────────
def _load(name: str):
    return json.loads(gzip.decompress((files("termwx") / "data" / name).read_bytes()))


@cache
def load_states() -> list[dict]:
    return _load("map_states.json.gz")


@cache
def load_counties() -> list[list[int]]:
    return _load("map_counties.json.gz")


@cache
def load_county_fips() -> list[int]:
    """The county FIPS code of each ring in load_counties(), same order."""
    return _load("map_county_fips.json.gz")


@cache
def _county_index() -> dict[int, list[int]]:
    out: dict[int, list[int]] = {}
    for i, fips in enumerate(load_county_fips()):
        out.setdefault(fips, []).append(i)
    return out


def county_rings(fips) -> list[list[int]]:
    """Outline rings (map_counties layout) of these counties."""
    rings, index = load_counties(), _county_index()
    return [rings[i] for f in fips for i in index.get(f, ())]


def is_watch(alert) -> bool:
    return bool(getattr(alert, "counties", None)) and not alert.polygons


@cache
def load_places() -> list[list]:
    return _load("map_places.json.gz")


def _k_bounds(view: View) -> tuple[int, int, int, int]:
    w, s, e, n = view.bounds()
    return math.floor(w * 1000), math.floor(s * 1000), math.ceil(e * 1000), math.ceil(n * 1000)


def cull(rings: list[list[int]], view: View) -> list[list[int]]:
    """Rings whose bounding box touches the view."""
    w, s, e, n = _k_bounds(view)
    return [r for r in rings if r[2] >= w and r[0] <= e and r[3] >= s and r[1] <= n]


def states_in_view(view: View) -> list[str]:
    """Postal codes of the US states the view touches (for the NWS alerts area query)."""
    return states_in_bbox(*view.bounds())


def states_in_bbox(west: float, south: float, east: float, north: float) -> list[str]:
    w, s = math.floor(west * 1000), math.floor(south * 1000)
    e, n = math.ceil(east * 1000), math.ceil(north * 1000)
    out = []
    for st in load_states():
        if st["id"] and any(r[2] >= w and r[0] <= e and r[3] >= s and r[1] <= n for r in st["rings"]):
            out.append(st["id"])
    return sorted(set(out))


def _ring_px(ring: list[int], view: View) -> list[tuple[float, float]]:
    cx, cy = view.center
    s = view.scale
    hw, hh = view.width / 2, view.height / 2
    out = []
    for i in range(4, len(ring) - 1, 2):
        x, y = world_xy(ring[i + 1] / 1000, ring[i] / 1000)
        out.append(((x - cx) * s + hw, (y - cy) * s + hh))
    return out


@dataclass(frozen=True)
class Place:
    name: str
    x: float  # output pixels
    y: float
    pop: int


def pick_places(view: View, max_n: int = 12, cell_w: float = 1, cell_h: float = 2) -> list[Place]:
    """The biggest towns in view whose labels ("• Name") don't collide, in output pixels.

    cell_w/cell_h say how many output pixels a terminal cell covers, so the
    collision check works in cells for both half-block and graphics output.
    """
    taken: list[tuple[float, float, float, float]] = []
    out: list[Place] = []
    mx, my = view.width / 2, view.height / 2
    for name, lat, lon, pop in load_places():
        x, y = view.to_px(lat / 1000, lon / 1000)
        col, row = x / cell_w, y / cell_h
        cols, rows = view.width / cell_w, view.height / cell_h
        box = (col - 1, row - 1, col + len(name) + 2, row + 1)
        if col < 0 or row < 0 or box[2] > cols or row >= rows:
            continue
        if abs(x - mx) < 3 * cell_w and abs(y - my) < 1.5 * cell_h:
            continue  # leave the home marker readable
        if any(box[0] < b[2] and b[0] < box[2] and box[1] < b[3] and b[1] < box[3] for b in taken):
            continue
        taken.append(box)
        out.append(Place(name, x, y, pop))
        if len(out) >= max_n:
            break
    return out


@lru_cache(maxsize=4)
def basemap(view: View, counties: bool = True) -> Image.Image:
    """Dark background with county and state lines. Cached: animating only composites."""
    img = Image.new("RGBA", (view.width, view.height), BG)
    draw = ImageDraw.Draw(img)
    big = view.width > 400  # graphics mode: thicker state lines read better
    if counties and view.span_mi <= COUNTY_MAX_SPAN[big]:
        for ring in cull(load_counties(), view):
            draw.line(_ring_px(ring, view), fill=COUNTY if big else COUNTY_DIM, width=1)
    for st in load_states():
        for ring in cull(st["rings"], view):
            draw.line(_ring_px(ring, view), fill=STATE, width=2 if big else 1)
    return img


def touches_view(polygons: list[list[tuple[float, float]]], view: View) -> bool:
    """Whether any (lat, lon) ring's bounding box overlaps the view."""
    w, s, e, n = view.bounds()
    for ring in polygons:
        lats, lons = [p[0] for p in ring], [p[1] for p in ring]
        if max(lons) >= w and min(lons) <= e and max(lats) >= s and min(lats) <= n:
            return True
    return False


def warning_rank(event: str) -> int:
    """0 for the most serious (tornado), larger for lesser and unlisted warnings."""
    order = list(WARNING_COLORS)
    return order.index(event) if event in order else len(order)


def warning_color(event: str) -> tuple[int, int, int]:
    return WARNING_COLORS.get(event, OTHER_WARNING)


def _poly_px(poly: list[tuple[float, float]], view: View) -> list[tuple[float, float]]:
    pts = [view.to_px(lat, lon) for lat, lon in poly]
    return pts + pts[:1] if pts and pts[0] != pts[-1] else pts


def compose(
    base: Image.Image,
    radar: Image.Image | None,
    view: View,
    warnings: list = (),
    tfrs: list = (),
    home: tuple[float, float] | None = None,
    places: list[Place] = (),
    font_px: int = 0,
    cursor: tuple[float, float] | None = None,
    markers=None,
    overlays=None,
    placefiles=(),
) -> Image.Image:
    """Base map + radar + outlines. `home` and `places` are drawn into the image only
    when given (graphics mode); the half-block renderer overlays them as text instead.
    `markers` (nexrad.storms.Markers) are drawn in both; storm IDs only with a font.
    `warnings` may include watches (alerts with counties and no polygon): their counties are
    shaded under the radar. `overlays` (overlays.Overlays): SPC outlook and mesoscale
    discussion outlines, and storm reports. `placefiles`: (placefile.Placefile, {icon file
    number: RGBA sheet}) pairs, drawn over the warnings and under the storm markers.

    warnings: objects with .event and .polygons ([(lat, lon), …] rings); tfrs: objects with .polygons.
    """
    img = base.copy()
    watches = sorted((w for w in warnings if is_watch(w)), key=lambda a: -warning_rank(a.event))
    warnings = [w for w in warnings if not is_watch(w)]
    watch_rings = [(w, cull(county_rings(w.counties), view)) for w in watches]
    if watch_rings:
        shade = Image.new("RGBA", img.size, (0, 0, 0, 0))
        sd = ImageDraw.Draw(shade)
        for w, rings in watch_rings:
            for ring in rings:
                sd.polygon(_ring_px(ring, view), fill=warning_color(w.event) + (WATCH_FILL_ALPHA,))
        img.alpha_composite(shade)
    if radar is not None:
        img.alpha_composite(radar)
    draw = ImageDraw.Draw(img)
    width = 3 if view.width > 400 else 1
    thin = 2 if view.width > 400 else 1
    if overlays is not None:
        for o in overlays.outlook:
            for poly in o.polygons:
                draw.line(_poly_px(poly, view), fill=_rgb(o.color), width=thin)
    for w, rings in watch_rings:
        for ring in rings:
            draw.line(_ring_px(ring, view), fill=warning_color(w.event) + (255,), width=1)
    if overlays is not None:
        for md in overlays.mds:
            for poly in md.polygons:
                draw.line(_poly_px(poly, view), fill=_rgb(MD_LINE), width=width)
    for t in tfrs:
        for poly in t.polygons:
            draw.line(_poly_px(poly, view), fill=TFR, width=width)
    # Draw the worst last so tornado outlines sit on top.
    for w in sorted(warnings, key=lambda a: -warning_rank(a.event)):
        for poly in w.polygons:
            draw.line(_poly_px(poly, view), fill=warning_color(w.event) + (255,), width=width)
    if placefiles:
        draw_placefiles(img, view, placefiles, font_px)
    if overlays is not None and overlays.reports:
        draw_reports(draw, view, overlays.reports, font_px)
    if markers:
        draw_markers(draw, view, markers, font_px)
    if places:
        font = _font(font_px)
        for p in places:
            r = max(2, font_px // 6)
            draw.ellipse((p.x - r, p.y - r, p.x + r, p.y + r), fill=LABEL)
            draw.text((p.x + 2.5 * r, p.y), p.name, fill=LABEL, font=font, anchor="lm",
                      stroke_width=max(1, font_px // 8), stroke_fill=BG)
    if home is not None:
        x, y = view.to_px(*home)
        r = max(4, font_px // 2)
        draw.line((x - r, y, x + r, y), fill=MARKER, width=2)
        draw.line((x, y - r, x, y + r), fill=MARKER, width=2)
    if cursor is not None:
        x, y = view.to_px(*cursor)
        r = max(6, font_px)
        for w, fill in ((4, BG), (2, CURSOR)):
            draw.line((x - r, y, x - r // 3, y), fill=fill, width=w)
            draw.line((x + r // 3, y, x + r, y), fill=fill, width=w)
            draw.line((x, y - r, x, y - r // 3), fill=fill, width=w)
            draw.line((x, y + r // 3, x, y + r), fill=fill, width=w)
    return img


MD_LINE = "#0a84ff"
PF_FONT_PX = 12  # GRLevelX sizes are for ~12 px text; scale them to the terminal's font


def _pf_icon(cell: Image.Image, f, angle: float, k: float) -> Image.Image:
    """An icon cell scaled by k and rotated clockwise about its hotspot, which ends up at the center."""
    if k != 1:
        cell = cell.resize((max(1, round(cell.width * k)), max(1, round(cell.height * k))), Image.LANCZOS)
    hx, hy = f.hx * k, f.hy * k
    half = math.ceil(max(math.hypot(x - hx, y - hy) for x in (0, cell.width) for y in (0, cell.height))) + 1
    canvas = Image.new("RGBA", (2 * half, 2 * half), (0, 0, 0, 0))
    canvas.alpha_composite(cell, (round(half - hx), round(half - hy)))
    return canvas.rotate(-angle, resample=Image.BICUBIC) if angle % 360 else canvas


def draw_placefiles(img: Image.Image, view: View, placefiles, font_px: int = 0) -> None:
    """GRLevelX placefiles: filled polygons and triangles, lines, then (with a font) icons and text.
    Items whose Threshold is shorter than the view's center-to-edge distance are left out."""
    from . import placefile as PF

    span = view.span_mi
    w, s, e, n = view.bounds()
    pad_lon, pad_lat = (e - w) * 0.05, (n - s) * 0.05
    k = max(0.5, font_px / PF_FONT_PX) if font_px else 0.0
    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)

    def near(lat: float, lon: float) -> bool:
        return w - pad_lon <= lon <= e + pad_lon and s - pad_lat <= lat <= n + pad_lat

    def touches(pts) -> bool:
        lats, lons = [p[0] for p in pts], [p[1] for p in pts]
        return max(lons) >= w and min(lons) <= e and max(lats) >= s and min(lats) <= n

    cache: dict = {}
    for pf, sheets in placefiles:
        for poly in pf.polygons:
            if PF.visible(poly, span) and touches(poly.points):
                draw.polygon([view.to_px(*p) for p in poly.points], fill=poly.color)
        for ln in pf.lines:
            if PF.visible(ln, span) and touches(ln.points):
                draw.line([view.to_px(*p) for p in ln.points], fill=ln.color,
                          width=max(1, round(ln.width * k)) if k else 1, joint="curve")
        if not k:
            continue  # half-blocks: icons become glyphs (render_radar.placefile_glyphs); no text
        for ic in pf.icons:
            f, sheet = pf.icon_files.get(ic.file), sheets.get(ic.file)
            if f is None or sheet is None or not PF.visible(ic, span) or not near(ic.lat, ic.lon):
                continue
            key = (id(sheet), ic.file, ic.index, round(ic.angle) % 360)
            if key not in cache:
                cell = PF.icon_cell(sheet, f, ic.index)
                cache[key] = None if cell is None else _pf_icon(cell, f, ic.angle, k)
            icon = cache[key]
            if icon is None:
                continue
            x, y = view.to_px(ic.lat, ic.lon)
            x, y = x + ic.dx * k, y - ic.dy * k
            layer.paste(icon, (round(x - icon.width / 2), round(y - icon.height / 2)), icon)  # clips at edges
        for tx in pf.texts:
            if not PF.visible(tx, span) or not near(tx.lat, tx.lon):
                continue
            x, y = view.to_px(tx.lat, tx.lon)
            px = max(8, round(tx.size * k))
            draw.text((x + tx.dx * k, y - tx.dy * k), tx.text, fill=tx.color, font=_font(px), anchor="mm",
                      stroke_width=max(1, px // 8), stroke_fill=BG)
    img.alpha_composite(layer)


def _rgb(hex_color: str) -> tuple[int, int, int, int]:
    h = hex_color.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), 255


def draw_reports(draw: ImageDraw.ImageDraw, view: View, reports, font_px: int = 0) -> None:
    """Storm reports: a colored dot each, with its letter (T, H, G, D, F…) when there's a font."""
    w, s, e, n = view.bounds()
    r = max(2, font_px // 2, round(view.width / 200))
    font = _font(max(8, int(font_px * 0.8))) if font_px else None
    for rep in sorted(reports, key=lambda x: x.kind == "T"):  # tornadoes on top
        if not (w <= rep.lon <= e and s <= rep.lat <= n):
            continue
        x, y = view.to_px(rep.lat, rep.lon)
        draw.ellipse((x - r, y - r, x + r, y + r), fill=_rgb(rep.color), outline=BG)
        if font is not None:
            draw.text((x, y), rep.letter, fill=BG, font=font, anchor="mm")


def hail_color(h) -> tuple[int, int, int, int] | None:
    """Big stones magenta, severe red, likely-but-small green; unlikely hail isn't drawn."""
    if h.size_in >= 2.0:
        return HAIL_BIG
    if h.posh >= 50 or h.size_in >= 1.0:
        return HAIL
    if h.poh >= 50:
        return HAIL_SMALL
    return None


def draw_markers(draw: ImageDraw.ImageDraw, view: View, markers, font_px: int = 0) -> None:
    """Storm tracks (past solid, forecast light blue with 15-minute ticks), mesocyclone rings
    to scale, hail triangles and TVS (inverted red triangles)."""
    px_km = view.width / (view.span_mi * MILE_M / 1000)
    s = max(3, font_px // 3, round(view.width / 160))  # symbol size
    line = 2 if view.width > 400 else 1
    for c in markers.cells:
        if len(c.past) > 1:
            draw.line([view.to_px(*p) for p in c.past], fill=TRACK, width=line)
        if len(c.forecast) > 1:
            pts = [view.to_px(*p) for p in c.forecast]
            draw.line(pts, fill=FORECAST, width=line)
            for x, y in pts[1:]:
                draw.ellipse((x - s / 2, y - s / 2, x + s / 2, y + s / 2), outline=FORECAST, width=1)
        x, y = view.to_px(c.lat, c.lon)
        draw.ellipse((x - s / 2, y - s / 2, x + s / 2, y + s / 2), fill=TRACK, outline=BG)
        if font_px and view.span_mi <= 160:
            draw.text((x + s, y - s), c.id, fill=TRACK, font=_font(int(font_px * 0.8)), anchor="lb",
                      stroke_width=max(1, font_px // 8), stroke_fill=BG)
    for m in markers.mesos:
        x, y = view.to_px(m.lat, m.lon)
        r = max(s, m.radius_km * px_km)
        strong = (m.rank or 0) >= 5
        draw.ellipse((x - r, y - r, x + r, y + r), outline=MESO if strong else MESO_WEAK,
                     width=line + 1 if strong else 1)
    for h in markers.hail:
        color = hail_color(h)
        if color is None:
            continue
        x, y = view.to_px(h.lat, h.lon)
        y -= s * 1.5  # above the cell's dot
        draw.polygon([(x, y - s), (x - s, y + s * 0.7), (x + s, y + s * 0.7)], fill=color, outline=BG)
    for tv in markers.tvs:
        x, y = view.to_px(tv.lat, tv.lon)
        k = s * 1.6
        tri = [(x, y + k), (x - k, y - k * 0.7), (x + k, y - k * 0.7)]
        if tv.elevated:
            draw.polygon(tri, outline=TVS, width=line + 1)
        else:
            draw.polygon(tri, fill=TVS, outline=BG)


@cache
def _font(px: int):
    try:
        return ImageFont.load_default(size=max(8, px))
    except (TypeError, OSError, ImportError):  # Pillow without FreeType
        return ImageFont.load_default()
