"""Rich renderables for the radar page: the half-block map (two pixels per cell,
with town names and the home marker as real text), the header and the legend."""

from __future__ import annotations

from datetime import datetime

from PIL import Image
from rich.color import Color
from rich.console import Console, ConsoleOptions, RenderResult
from rich.segment import Segment
from rich.style import Style
from rich.text import Text

from . import overlays as O
from . import radar as R
from .aviation import bearing_deg
from .nexrad import products as P
from .nexrad.level3 import Scan
from .nexrad.products import Product
from .nexrad.sites import KM_PER_MI, Site
from .render import ACCENT, DIM, LABEL, hhmm
from .render_drone import _local

UPPER = "▀"
TEXT_FG = "#e6edf3"
WARN = "#d29922"
CURSOR = "#ffd60a"
COVERAGE_KM = 460  # super-res reflectivity reaches 460 km


class HalfBlock:
    """An RGB(A) image drawn with ▀: the top pixel is the foreground, the bottom one the background.

    overlays maps (row, col) to (char, Style); the cell keeps its background color
    (the average of its two pixels) so labels sit on the map instead of in a box.
    """

    def __init__(self, img: Image.Image, overlays: dict[tuple[int, int], tuple[str, Style]] | None = None):
        self.img = img.convert("RGB")
        self.overlays = overlays or {}

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        w, h = self.img.size
        px = self.img.load()
        styles: dict = {}

        def style(top, bottom) -> Style:
            key = (top, bottom)
            st = styles.get(key)
            if st is None:
                st = styles[key] = Style(color=Color.from_rgb(*top), bgcolor=Color.from_rgb(*bottom))
            return st

        newline = Segment.line()
        for row in range(h // 2):
            y = row * 2
            run_style, run = None, []
            for col in range(w):
                top, bottom = px[col, y], px[col, y + 1]
                over = self.overlays.get((row, col))
                if over is not None:
                    ch, ost = over
                    avg = tuple((a + b) // 2 for a, b in zip(top, bottom))
                    st = Style(bgcolor=Color.from_rgb(*avg)) + ost
                else:
                    ch, st = UPPER, style(top, bottom)
                if st is not run_style and run:
                    yield Segment("".join(run), run_style)
                    run = []
                run_style = st
                run.append(ch)
            if run:
                yield Segment("".join(run), run_style)
            yield newline


def overlays(places: list[R.Place], home_px: tuple[float, float] | None, cols: int, rows: int,
             cell_w: float = 1, cell_h: float = 2,
             cursor_px: tuple[float, float] | None = None,
             marks: list[tuple[float, float, str, Style]] = ()) -> dict[tuple[int, int], tuple[str, Style]]:
    """Text overlays for the half-block map: "• Name" per town, storm markers (`marks`: x, y,
    text, style in output pixels), ✚ at home and ✛ for the sample cursor."""
    out: dict[tuple[int, int], tuple[str, Style]] = {}
    dot = Style(color="#c9d1d9")
    name = Style(color=TEXT_FG)
    for p in places:
        row, col = int(p.y // cell_h), int(p.x // cell_w)
        if not (0 <= row < rows):
            continue
        for i, ch in enumerate("•" + p.name):
            if 0 <= col + i < cols:
                out[(row, col + i)] = (ch, dot if i == 0 else name)
    for x, y, text, style in marks:
        row, col = int(y // cell_h), int(x // cell_w)
        if 0 <= row < rows:
            for i, ch in enumerate(text):
                if 0 <= col + i < cols:
                    out[(row, col + i)] = (ch, style)
    if home_px is not None:
        row, col = int(home_px[1] // cell_h), int(home_px[0] // cell_w)
        if 0 <= row < rows and 0 <= col < cols:
            out[(row, col)] = ("✚", Style(color="#ffffff", bold=True))
    if cursor_px is not None:
        row, col = int(cursor_px[1] // cell_h), int(cursor_px[0] // cell_w)
        if 0 <= row < rows and 0 <= col < cols:
            out[(row, col)] = ("✛", Style(color=CURSOR, bold=True))
    return out


def _rgb(c: tuple[int, ...]) -> str:
    return f"#{c[0]:02x}{c[1]:02x}{c[2]:02x}"


def marker_glyphs(markers, view: R.View) -> list[tuple[float, float, str, Style]]:
    """Half-block stand-ins for the symbols that are too small to read as pixels: storm IDs
    (zoomed in), ◉ strong mesocyclones, ▲ hail, ▼ TVS. Later entries win a cell."""
    out: list[tuple[float, float, str, Style]] = []
    if not markers:
        return out
    if view.span_mi <= 160:
        for c in markers.cells:
            x, y = view.to_px(c.lat, c.lon)
            out.append((x + 1, y, c.id, Style(color=TEXT_FG)))
    for m in markers.mesos:
        if (m.rank or 0) >= 5:
            out.append((*view.to_px(m.lat, m.lon), "◉", Style(color=_rgb(R.MESO), bold=True)))
    for h in markers.hail:
        if (color := R.hail_color(h)) is not None:
            out.append((*view.to_px(h.lat, h.lon), "▲", Style(color=_rgb(color), bold=True)))
    for tv in markers.tvs:
        out.append((*view.to_px(tv.lat, tv.lon), "▽" if tv.elevated else "▼", Style(color=_rgb(R.TVS), bold=True)))
    return out


def report_glyphs(overlays, view: R.View) -> list[tuple[float, float, str, Style]]:
    """Storm reports as their letters (T tornado, H hail, G/D wind, F flood…), tornadoes last so they win."""
    if overlays is None:
        return []
    w, s, e, n = view.bounds()
    out = []
    for r in sorted(overlays.reports, key=lambda x: x.kind == "T"):
        if w <= r.lon <= e and s <= r.lat <= n:
            out.append((*view.to_px(r.lat, r.lon), r.letter, Style(color=r.color, bold=True)))
    return out


def placefile_glyphs(placefiles, view: R.View) -> list[tuple[float, float, str, Style]]:
    """Placefile icons as a dot in the icon's own color (half-block mode can't draw the icon)."""
    from . import placefile as PF

    out = []
    w, s, e, n = view.bounds()
    colors: dict = {}
    for pf, sheets in placefiles:
        for ic in pf.icons:
            if not (w <= ic.lon <= e and s <= ic.lat <= n) or not PF.visible(ic, view.span_mi):
                continue
            key = (ic.file, ic.index)
            if key not in colors:
                f, sheet = pf.icon_files.get(ic.file), sheets.get(ic.file)
                cell = PF.icon_cell(sheet, f, ic.index) if f and sheet else None
                colors[key] = "#{:02x}{:02x}{:02x}".format(*PF.icon_color(cell)) if cell else "#e6edf3"
            out.append((*view.to_px(ic.lat, ic.lon), "•", Style(color=colors[key], bold=True)))
        colors.clear()
    return out


def placefiles_legend(t: Text, placefiles) -> None:
    for x in placefiles or ():
        if x.placefile is None and not x.error:
            continue
        t.append("  ◆ ", style=f"bold {ACCENT}")
        t.append(x.title[:28], style=LABEL)
        if x.error:
            t.append(" ⚠", style="bold yellow")


def overlays_legend(t: Text, overlays) -> None:
    if overlays is None:
        return
    if overlays.outlook:
        top = overlays.outlook[-1]
        t.append("  ▭ ", style=f"bold {top.color}")
        t.append(f"SPC {top.name}" if top.label != "TSTM" else "SPC thunder", style=LABEL)
    if overlays.mds:
        t.append("  ▭ ", style=f"bold {R.MD_LINE}")
        t.append("MD " + ", ".join(str(m.number) for m in overlays.mds[:3]), style=LABEL)
    kinds = sorted({r.kind for r in overlays.reports}, key=list(O.REPORT_KINDS).index)
    for k in kinds:
        letter, name, color = O.REPORT_KINDS[k]
        t.append(f"  {letter} ", style=f"bold {color}")
        t.append(name.replace("thunderstorm ", "t-storm "), style=LABEL)


def markers_legend(t: Text, markers) -> None:
    if not markers:
        return
    t.append("  ● ", style=TEXT_FG)
    t.append("cells", style=LABEL)
    if markers.mesos:
        t.append("  ◯ ", style=f"bold {_rgb(R.MESO)}")
        t.append("meso", style=LABEL)
    if any(R.hail_color(h) for h in markers.hail):
        t.append("  ▲ ", style=f"bold {_rgb(R.HAIL)}")
        t.append("hail", style=LABEL)
    if markers.tvs:
        t.append("  ▼ ", style=f"bold {_rgb(R.TVS)}")
        t.append("TVS", style=LABEL)


def span_text(span_mi: float, units: str = "imperial") -> str:
    if units == "metric":
        return f"≈{span_mi * 1.609344:.0f} km across"
    return f"≈{span_mi:g} mi across"


def header(place: str, frame: datetime | None, index: int, count: int, now: datetime, span_mi: float,
           units: str, playing: bool, loading: bool, stale: bool, error: str, tz: str | None = None,
           source: str = "") -> Text:
    t = Text()
    t.append("Radar", style=f"bold {ACCENT}")
    if source:
        t.append(f" {source}", style=f"bold {TEXT_FG}")
    if place:
        t.append(f" · {place}", style=TEXT_FG)
    if frame is not None:
        local = _local(frame, tz or "")
        age = max(0, int((now - frame).total_seconds() // 60))
        latest = index == count - 1
        t.append(f"  {hhmm(local)}", style=f"bold {TEXT_FG}" if latest else TEXT_FG)
        t.append(f" · {age} min ago · frame {index + 1}/{count}", style=LABEL)
        t.append("  ▶" if playing else "  ⏸", style=ACCENT)
    elif not error:
        t.append("  loading radar…", style=DIM)
    t.append(f"  {span_text(span_mi, units)}", style=LABEL)
    if loading and frame is not None:
        t.append("  updating…", style=DIM)
    if stale:
        t.append("  offline: cached frame time", style=WARN)
    if error:
        t.append(f"  {error}", style=WARN)
    return t


def source_text(site: Site | None, product: Product | None, scan: Scan | None) -> str:
    """"KGSP Reflectivity 0.5°" for single-site data; empty for the mosaic."""
    if site is None or product is None:
        return ""
    out = f"{site.id} {product.name}"
    if scan is not None:
        out += f" {scan.elevation:g}°"
    return out


def product_legend(t: Text, product: Product | None, units: str) -> None:
    if product is None or product.reflectivity:
        t.append("dBZ ", style=LABEL)
        for dbz in R.LEGEND_DBZ:
            t.append("██", style=R.dbz_color(dbz))
            t.append(f"{dbz} ", style=DIM)
        return
    _, unit = P.display(product, 0.0, units)
    t.append(f"{unit or 'CC'} ", style=LABEL)
    for v in product.legend:
        r, g, b = P.interpolate(product.stops, v)
        t.append("██", style=f"#{r:02x}{g:02x}{b:02x}")
        t.append(P.label(product, v, units) + " ", style=DIM)
    if product.shows_rf:
        r, g, b = P.RF_COLOR
        t.append("██", style=f"#{r:02x}{g:02x}{b:02x}")
        t.append("RF ", style=DIM)


def legend(warnings: list, tfrs: int, graphics: bool, product: Product | None = None,
           units: str = "imperial", site: Site | None = None, markers=None, overlays=None,
           placefiles=()) -> Text:
    t = Text()
    product_legend(t, product, units)
    markers_legend(t, markers)
    events = sorted({w.event for w in warnings}, key=R.warning_rank)
    watches = {w.event for w in warnings if R.is_watch(w)}
    for e in events:
        r, g, b = R.warning_color(e)
        t.append("  ▨ " if e in watches else "  ▭ ", style=f"bold #{r:02x}{g:02x}{b:02x}")
        t.append(e.replace(" Warning", ""), style=LABEL)
    overlays_legend(t, overlays)
    placefiles_legend(t, placefiles)
    if tfrs:
        t.append("  ▭ ", style="bold #bf5af2")
        t.append("TFR", style=LABEL)
    if site is not None:
        t.append(f"   Radar: NWS {site.network} Level 3 ({site.id}) via AWS, mosaic: IEM · Map: Natural Earth", style=DIM)
    else:
        t.append("   Radar: Iowa Environmental Mesonet · Map: Natural Earth", style=DIM)
    if not graphics:
        t.append(" · ✚ you", style=DIM)
    return t


def coverage_message(place: str) -> Text:
    t = Text()
    t.append("No radar here. ", style=f"bold {WARN}")
    t.append(f"{place or 'This location'} is outside the IEM mosaic (the lower 48) and more than "
             f"{COVERAGE_KM // KM_PER_MI:.0f} mi from any NEXRAD site.", style=LABEL)
    return t


def sample_text(cursor: tuple[float, float], value: float | str | None, product: Product | None,
                site: Site | None, units: str = "imperial", markers=None, notes: list[str] = ()) -> Text:
    """The sample cursor's readout: position, the value under it, and where it is from the radar."""
    t = Text()
    t.append("✛ ", style=f"bold {CURSOR}")
    t.append(f"{cursor[0]:.3f}, {cursor[1]:.3f}  ", style=LABEL)
    if product is None:
        t.append("no single-site data", style=DIM)
    elif value is None:
        t.append("no echo", style=DIM)
    elif value == "RF":
        t.append("range folded", style="bold #b05cc6")
    else:
        t.append(P.fmt(product, float(value), units), style=f"bold {TEXT_FG}")
    if site is not None:
        km = site.distance_km(*cursor)
        dist = f"{km:.0f} km" if units == "metric" else f"{km / KM_PER_MI:.0f} mi"
        brg = bearing_deg(site.lat, site.lon, *cursor)
        t.append(f"  {dist} {compass(brg)} of {site.id}", style=DIM)
    near = (markers.nearest(*cursor) if markers else []) + list(notes)
    if near:
        t.append("  " + " · ".join(near), style=f"bold {CURSOR}")
    t.append("   arrows move · i done", style=DIM)
    return t


def compass(deg: float) -> str:
    return ("N", "NE", "E", "SE", "S", "SW", "W", "NW")[round(deg / 45) % 8]
