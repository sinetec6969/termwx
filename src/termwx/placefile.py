"""GRLevelX placefiles: the plain-text overlay format GR2Analyst, GRLevel3 and Supercell Wx read.

A placefile is a list of statements, one per line:

    Title: Spotter positions            Refresh: 1  (minutes)   RefreshSeconds: 30
    Threshold: 999                      (nautical miles; see Item.threshold)
    Color: 255 255 0 [alpha]            (applies to the lines, polygons and text that follow)
    Font: 1, 11, 0, "Courier New"       (number, pixels, flags, face)
    IconFile: 1, 30, 30, 15, 15, "sheet.png"   (number, cell width, height, hotspot x, y, URL)
    Icon: lat, lon, angle, file, icon[, "hover"]
    Text: lat, lon, font, "text"[, "hover"]
    Place: lat, lon, label text
    Line: width, flags[, "hover"]        then "lat, lon" lines, then End:
    Polygon:                             "lat, lon[, r, g, b[, a]]" lines, then End:
    Triangles:                           likewise, three vertices per triangle
    Object: lat, lon  … End:             inside, Icon/Text positions are pixel offsets (+y up)

Comments start with ";" or "//". Hover text may be several quoted strings in a row and
uses "\\n" for line breaks. Statements termwx doesn't draw (TimeRange, lines inside an
Object, …) are skipped, not errors.

This module only parses and answers questions about the result; drawing lives in radar.py
(terminal) and web/radar.py + static/radar.js (browser).
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from urllib.parse import urljoin

import numpy as np
from PIL import Image

NM_PER_MI = 0.868976
DEFAULT_REFRESH_S = 60
MIN_REFRESH_S = 15
DEFAULT_FONT_PX = 11
MAX_ITEMS = 50_000  # a sanity cap; real placefiles run to a few thousand

RGBA = tuple[int, int, int, int]
LatLon = tuple[float, float]


@dataclass
class IconFile:
    number: int
    w: int
    h: int
    hx: int  # hotspot: the pixel of each cell that sits on the coordinate
    hy: int
    url: str  # absolute


@dataclass
class Item:
    threshold: float  # shown only while the view's center-to-edge distance is at most this (nm)


@dataclass
class Line(Item):
    points: list[LatLon]
    width: float
    color: RGBA
    hover: str = ""


@dataclass
class Polygon(Item):
    points: list[LatLon]
    color: RGBA


@dataclass
class Icon(Item):
    lat: float
    lon: float
    angle: float  # degrees clockwise
    file: int
    index: int  # 1-based, row by row across the sheet
    hover: str = ""
    dx: float = 0.0  # pixel offset (+x right, +y up), inside an Object
    dy: float = 0.0


@dataclass
class Text(Item):
    lat: float
    lon: float
    text: str
    color: RGBA
    size: int  # pixels
    hover: str = ""
    dx: float = 0.0
    dy: float = 0.0


@dataclass
class Placefile:
    title: str = ""
    refresh_s: int = DEFAULT_REFRESH_S
    icon_files: dict[int, IconFile] = field(default_factory=dict)
    lines: list[Line] = field(default_factory=list)
    polygons: list[Polygon] = field(default_factory=list)
    icons: list[Icon] = field(default_factory=list)
    texts: list[Text] = field(default_factory=list)
    skipped: int = 0  # statements read but not drawn

    def __len__(self) -> int:
        return len(self.lines) + len(self.polygons) + len(self.icons) + len(self.texts)


# ── parsing ────────────────────────────────────────────────────────────────
_STATEMENT = re.compile(r"^\s*([A-Za-z]+)\s*:\s*(.*?)\s*$")
_QUOTED = re.compile(r'"((?:[^"\\]|\\.)*)"')


def _args(s: str) -> tuple[list[str], str]:
    """Split "1, 2, 0, \"a\" \"b\"" into (["1", "2", "0"], "ab"): plain comma-separated
    values, then the quoted strings (joined, with \\n escapes undone)."""
    first = s.find('"')
    plain, quoted = (s, "") if first < 0 else (s[:first], s[first:])
    vals = [v.strip() for v in plain.split(",")]
    while vals and vals[-1] == "":
        vals.pop()
    strings = _QUOTED.findall(quoted)
    text = "".join(strings).replace("\\n", "\n").replace('\\"', '"').strip()
    if quoted and not strings:  # an unterminated quote: take the rest as-is
        text = quoted.strip('" ')
    return vals, text


def _quoted_list(s: str) -> list[str]:
    first = s.find('"')
    return [] if first < 0 else [q.replace("\\n", "\n").replace('\\"', '"') for q in _QUOTED.findall(s[first:])]


def _color(s: str) -> RGBA | None:
    try:
        nums = [int(float(v)) for v in re.split(r"[\s,]+", s.strip()) if v]
    except ValueError:
        return None
    if len(nums) < 3:
        return None
    r, g, b = (max(0, min(255, v)) for v in nums[:3])
    a = max(0, min(255, nums[3])) if len(nums) > 3 else 255
    return r, g, b, a


def _latlon(vals: list[str]) -> LatLon | None:
    try:
        lat, lon = float(vals[0]), float(vals[1])
    except (IndexError, ValueError):
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    return lat, lon


def _vertex(line: str) -> tuple[LatLon, RGBA | None] | None:
    vals = [v.strip() for v in line.split(",")]
    ll = _latlon(vals)
    if ll is None:
        return None
    color = _color(" ".join(vals[2:])) if len(vals) >= 5 else None
    return ll, color


def parse(text: str, base_url: str = "") -> Placefile:
    """Parse a placefile. Never raises: lines it can't read are counted in .skipped."""
    pf = Placefile()
    color: RGBA = (255, 255, 255, 255)
    threshold = 999.0
    fonts: dict[int, int] = {}
    obj: LatLon | None = None  # inside Object: … End:
    obj_threshold = threshold
    block: str | None = None  # "line", "polygon", "triangles", "objline"
    pts: list[tuple[LatLon, RGBA | None]] = []
    line_args: tuple[float, str] = (1.0, "")

    def close_block() -> None:
        nonlocal block, pts
        th = threshold
        if block == "line" and len(pts) >= 2:
            pf.lines.append(Line(th, [p for p, _ in pts], line_args[0], color, line_args[1]))
        elif block == "polygon" and len(pts) >= 3:
            pf.polygons.append(Polygon(th, [p for p, _ in pts], pts[0][1] or color))
        elif block == "triangles":
            for i in range(0, len(pts) - 2, 3):
                tri = pts[i:i + 3]
                pf.polygons.append(Polygon(th, [p for p, _ in tri], tri[0][1] or color))
        elif block == "objline":
            pf.skipped += 1
        block, pts = None, []

    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith((";", "//")):
            continue
        if len(pf) >= MAX_ITEMS:
            break
        m = _STATEMENT.match(line)
        if block is not None and (m is None or m.group(1).lower() != "end"):
            if block != "objline":
                v = _vertex(line)
                if v is None:
                    pf.skipped += 1
                else:
                    pts.append(v)
            continue
        if m is None:
            pf.skipped += 1
            continue
        key, rest = m.group(1).lower(), m.group(2)
        vals, quoted = _args(rest)
        try:
            if key == "end":
                if block is not None:
                    close_block()
                elif obj is not None:
                    obj, threshold = None, obj_threshold
            elif key == "title":
                pf.title = rest.strip().strip('"')
            elif key == "refresh":
                pf.refresh_s = max(MIN_REFRESH_S, int(float(vals[0]) * 60))
            elif key == "refreshseconds":
                pf.refresh_s = max(MIN_REFRESH_S, int(float(vals[0])))
            elif key == "threshold":
                threshold = float(vals[0])
            elif key == "color":
                color = _color(rest) or color
            elif key == "font":
                fonts[int(vals[0])] = max(6, min(48, int(float(vals[1]))))
            elif key == "iconfile":
                n, w, h, hx, hy = (int(float(v)) for v in vals[:5])
                url = quoted or (vals[5] if len(vals) > 5 else "")
                if url and w > 0 and h > 0:
                    pf.icon_files[n] = IconFile(n, w, h, hx, hy, urljoin(base_url, url) if base_url else url)
            elif key == "object":
                obj = _latlon(vals)
                obj_threshold = threshold
                if obj is None:
                    pf.skipped += 1
            elif key == "icon":
                angle, file, index = float(vals[2]), int(float(vals[3])), int(float(vals[4]))
                if obj is not None:
                    pf.icons.append(Icon(threshold, *obj, angle, file, index, quoted, float(vals[0]), float(vals[1])))
                elif (ll := _latlon(vals)) is not None:
                    pf.icons.append(Icon(threshold, *ll, angle, file, index, quoted))
                else:
                    pf.skipped += 1
            elif key == "text":
                strings = _quoted_list(rest)
                label = strings[0].strip() if strings else ""
                hover = "".join(strings[1:]).strip()
                size = fonts.get(int(float(vals[2])), DEFAULT_FONT_PX) if len(vals) > 2 else DEFAULT_FONT_PX
                if label:
                    if obj is not None:
                        pf.texts.append(Text(threshold, *obj, label, color, size, hover, float(vals[0]), float(vals[1])))
                    elif (ll := _latlon(vals)) is not None:
                        pf.texts.append(Text(threshold, *ll, label, color, size, hover))
                    else:
                        pf.skipped += 1
            elif key == "place":
                parts = rest.split(",", 2)
                ll = _latlon(parts)
                if ll is not None and len(parts) > 2 and parts[2].strip():
                    pf.texts.append(Text(threshold, *ll, parts[2].strip().strip('"'), color, fonts.get(1, DEFAULT_FONT_PX)))
            elif key == "line":
                line_args = (float(vals[0]) if vals else 1.0, quoted)
                block, pts = ("objline" if obj is not None else "line"), []
            elif key == "polygon":
                block, pts = "polygon", []
            elif key == "triangles":
                block, pts = "triangles", []
            else:
                pf.skipped += 1  # TimeRange, Image, … : not drawn
        except (IndexError, ValueError):
            pf.skipped += 1
    if block is not None:
        close_block()
    return pf


# ── questions about a parsed placefile ─────────────────────────────────────
def view_range_nm(span_mi: float) -> float:
    """A view's center-to-edge distance in nautical miles: what Threshold is compared with."""
    return span_mi / 2 * NM_PER_MI


def visible(item: Item, span_mi: float) -> bool:
    return item.threshold >= view_range_nm(span_mi)


def _km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 12742.0 * math.asin(min(1.0, math.sqrt(a)))


def hover_near(placefiles: list[Placefile], lat: float, lon: float, span_mi: float, within_km: float,
               limit: int = 2) -> list[str]:
    """Hover text of the closest visible icons/text to a point, one line each."""
    hits: list[tuple[float, str]] = []
    for pf in placefiles:
        for it in (*pf.icons, *pf.texts):
            if it.hover and visible(it, span_mi):
                d = _km(lat, lon, it.lat, it.lon)
                if d <= within_km:
                    hits.append((d, " · ".join(x.strip() for x in it.hover.splitlines() if x.strip())))
        for ln in pf.lines:
            if ln.hover and visible(ln, span_mi):
                d = min(_km(lat, lon, *p) for p in ln.points)
                if d <= within_km:
                    hits.append((d, " · ".join(x.strip() for x in ln.hover.splitlines() if x.strip())))
    hits.sort(key=lambda h: h[0])
    out: list[str] = []
    for _, text in hits:
        if text not in out:
            out.append(text)
        if len(out) >= limit:
            break
    return out


# ── icon sheets ────────────────────────────────────────────────────────────
def sheet_rgba(img: Image.Image) -> Image.Image:
    """Icon sheets without an alpha channel use black as transparent (GRLevelX's convention)."""
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        return img.convert("RGBA")
    rgb = img.convert("RGB")
    alpha = rgb.convert("L").point(lambda v: 0 if v < 8 else 255)
    out = rgb.convert("RGBA")
    out.putalpha(alpha)
    return out


def icon_cell(sheet: Image.Image, f: IconFile, index: int) -> Image.Image | None:
    """Cell `index` (1-based, row by row) of an icon sheet, or None if it's off the sheet."""
    cols = sheet.width // f.w
    if cols <= 0 or index < 1:
        return None
    row, col = divmod(index - 1, cols)
    box = (col * f.w, row * f.h, (col + 1) * f.w, (row + 1) * f.h)
    if box[3] > sheet.height:
        return None
    return sheet.crop(box)


def icon_color(cell: Image.Image) -> tuple[int, int, int]:
    """The average color of an icon's opaque pixels (for a one-character stand-in)."""
    a = np.asarray(cell.convert("RGBA"))
    opaque = a[a[..., 3] > 128]
    if not len(opaque):
        return 255, 255, 255
    r, g, b = (int(v) for v in opaque[:, :3].mean(axis=0))
    return r, g, b
