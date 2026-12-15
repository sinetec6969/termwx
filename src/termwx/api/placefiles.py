"""Fetch the configured GRLevelX placefiles and their icon sheets, each on its own Refresh
interval, shared by everything that draws them (one feed per process)."""

from __future__ import annotations

import asyncio
import io
import time
from dataclasses import dataclass, field

from PIL import Image, UnidentifiedImageError

from .. import placefile as PF
from .http import FetchError

SHEET_TTL = 6 * 3600.0  # icon sheets hardly ever change
SHEET_RETRY = 600.0  # after a failed sheet download
ERROR_RETRY = 60.0  # after a failed placefile download with nothing to show
MAX_SHEET_PX = 4096
ERRORS = (FetchError, ValueError, OSError, UnidentifiedImageError)


@dataclass
class Loaded:
    url: str
    placefile: PF.Placefile | None = None
    error: str = ""
    stale: bool = False
    sheets: dict[int, Image.Image] = field(default_factory=dict)  # IconFile number → RGBA sheet
    at: float = 0.0  # time.monotonic() of the last attempt

    @property
    def title(self) -> str:
        if self.placefile and self.placefile.title:
            return self.placefile.title
        return self.url.split("://", 1)[-1][:60]


class PlacefileFeed:
    def __init__(self) -> None:
        self._files: dict[str, Loaded] = {}
        self._sheets: dict[str, tuple[float, Image.Image | None]] = {}
        self._sheet_png: dict[str, bytes] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def _due(self, entry: Loaded | None) -> bool:
        if entry is None:
            return True
        every = entry.placefile.refresh_s if entry.placefile else ERROR_RETRY
        return time.monotonic() - entry.at >= every

    async def _sheet(self, http, url: str) -> Image.Image | None:
        hit = self._sheets.get(url)
        now = time.monotonic()
        if hit and now - hit[0] < (SHEET_TTL if hit[1] is not None else SHEET_RETRY):
            return hit[1]
        try:
            raw = await http.get_bytes(url)
            img = Image.open(io.BytesIO(raw))
            if img.width > MAX_SHEET_PX or img.height > MAX_SHEET_PX:
                raise ValueError("icon sheet too large")
            sheet = PF.sheet_rgba(img)
        except ERRORS:
            sheet = hit[1] if hit else None
        self._sheets[url] = (now, sheet)
        self._sheet_png.pop(url, None)
        return sheet

    async def _load(self, http, url: str) -> Loaded:
        lock = self._locks.setdefault(url, asyncio.Lock())
        async with lock:
            entry = self._files.get(url)
            if not self._due(entry):
                return entry
            out = Loaded(url, at=time.monotonic())
            try:
                text, out.stale = await http.get_text_cached(url)
                out.placefile = await asyncio.to_thread(PF.parse, text, url)
            except ERRORS as e:
                out.error = str(e) or type(e).__name__
                if entry and entry.placefile:  # keep showing the last good copy
                    out.placefile, out.sheets, out.stale = entry.placefile, entry.sheets, True
            if out.placefile and not out.error:
                for n, f in out.placefile.icon_files.items():
                    if f.url.startswith(("http://", "https://")):
                        sheet = await self._sheet(http, f.url)
                        if sheet is not None:
                            out.sheets[n] = sheet
            self._files[url] = out
            return out

    async def get(self, http, urls: list[str]) -> list[Loaded]:
        """The placefiles at these URLs, in the same order, refetched when their Refresh is due."""
        for gone in set(self._files) - set(urls):
            self._files.pop(gone, None)
        return list(await asyncio.gather(*(self._load(http, u) for u in urls)))

    def loaded(self, url: str) -> Loaded | None:
        return self._files.get(url)

    def sheet_png(self, url: str) -> bytes | None:
        """A loaded icon sheet, transparent where it should be, as PNG (for the web map)."""
        if url in self._sheet_png:
            return self._sheet_png[url]
        hit = self._sheets.get(url)
        if not hit or hit[1] is None:
            return None
        buf = io.BytesIO()
        hit[1].save(buf, "PNG")
        self._sheet_png[url] = buf.getvalue()
        return self._sheet_png[url]
