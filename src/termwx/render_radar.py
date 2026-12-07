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

from . import radar as R
from .render import ACCENT, DIM, LABEL, hhmm
from .render_drone import _local

UPPER = "▀"
TEXT_FG = "#e6edf3"
WARN = "#d29922"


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
             cell_w: float = 1, cell_h: float = 2) -> dict[tuple[int, int], tuple[str, Style]]:
    """Text overlays for the half-block map: "• Name" per town and ✚ at home."""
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
    if home_px is not None:
        row, col = int(home_px[1] // cell_h), int(home_px[0] // cell_w)
        if 0 <= row < rows and 0 <= col < cols:
            out[(row, col)] = ("✚", Style(color="#ffffff", bold=True))
    return out


def span_text(span_mi: float, units: str = "imperial") -> str:
    if units == "metric":
        return f"≈{span_mi * 1.609344:.0f} km across"
    return f"≈{span_mi:g} mi across"


def header(place: str, frame: datetime | None, index: int, count: int, now: datetime, span_mi: float,
           units: str, playing: bool, loading: bool, stale: bool, error: str, tz: str | None = None) -> Text:
    t = Text()
    t.append("Radar", style=f"bold {ACCENT}")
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


def legend(warnings: list, tfrs: int, graphics: bool) -> Text:
    t = Text()
    t.append("dBZ ", style=LABEL)
    for dbz in R.LEGEND_DBZ:
        t.append("██", style=R.dbz_color(dbz))
        t.append(f"{dbz} ", style=DIM)
    events = sorted({w.event for w in warnings}, key=R.warning_rank)
    for e in events:
        r, g, b = R.warning_color(e)
        t.append("  ▭ ", style=f"bold #{r:02x}{g:02x}{b:02x}")
        t.append(e.replace(" Warning", ""), style=LABEL)
    if tfrs:
        t.append("  ▭ ", style="bold #bf5af2")
        t.append("TFR", style=LABEL)
    t.append("   Radar: Iowa Environmental Mesonet · Map: Natural Earth", style=DIM)
    if not graphics:
        t.append(" · ✚ you", style=DIM)
    return t


def coverage_message(place: str) -> Text:
    t = Text()
    t.append("No radar here. ", style=f"bold {WARN}")
    t.append(f"termwx's radar is the IEM NEXRAD mosaic, which covers the lower 48 states; "
             f"{place or 'this location'} is outside it.", style=LABEL)
    return t
