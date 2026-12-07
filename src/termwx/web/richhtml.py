"""Rich renderables → HTML, so the web pages reuse the TUI's renderers verbatim.

Dense panels (TAF timeline, winds aloft, PIREPs, drone check details, satellite
detail, the animated sky…) are rendered by the same code the terminal uses, at the
browser's measured width in monospace columns, and shown in a <pre>.
"""

from __future__ import annotations

import io

from markupsafe import Markup
from rich.console import Console, RenderableType
from rich.terminal_theme import TerminalTheme

# The TUI's dark palette, so named colors ("dim", "red"…) match what the terminal shows.
THEME = TerminalTheme(
    (13, 17, 23), (230, 237, 243),
    [(13, 17, 23), (248, 81, 73), (63, 185, 80), (210, 153, 34), (88, 166, 255), (188, 140, 255), (57, 197, 207), (201, 209, 217)],
    [(110, 118, 129), (255, 123, 114), (86, 211, 100), (227, 179, 65), (121, 192, 255), (210, 168, 255), (86, 212, 221), (255, 255, 255)],
)

MIN_COLS, MAX_COLS = 28, 140


def clamp_cols(cols: int | str | None, default: int = 44) -> int:
    try:
        n = int(cols)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return max(MIN_COLS, min(MAX_COLS, n))


def to_html(renderable: RenderableType, width: int) -> Markup:
    """The renderable as styled <span>s (no wrapper); put it inside a <pre class="rich">."""
    console = Console(
        width=width, record=True, file=io.StringIO(), color_system="truecolor", force_terminal=True,
        legacy_windows=False, emoji=False, highlight=False,
    )
    console.print(renderable)
    html = console.export_html(theme=THEME, inline_styles=True, code_format="{code}")
    return Markup(html.rstrip("\n"))


def pre(renderable: RenderableType, width: int, cls: str = "") -> Markup:
    return Markup(f'<pre class="rich {cls}">') + to_html(renderable, width) + Markup("</pre>")
