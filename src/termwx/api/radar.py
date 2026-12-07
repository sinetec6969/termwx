"""Iowa Environmental Mesonet NEXRAD N0Q composite (lower 48): the latest frame
time and timestamped 256×256 map tiles. No key.

Timestamped frames never change once published, so tiles are kept in an
in-memory LRU and each refresh only fetches what's new.
"""

from __future__ import annotations

import asyncio
import io
from collections import OrderedDict
from datetime import datetime, timezone

from PIL import Image, UnidentifiedImageError

from ..radar import clean_tile
from .http import FetchError, Http

IEM = "https://mesonet.agron.iastate.edu"
LATEST_URL = f"{IEM}/data/gis/images/4326/USCOMP/n0q_0.json"
TILE_URL = IEM + "/cache/tile.py/1.0.0/ridge::USCOMP-N0Q-{stamp}/{z}/{x}/{y}.png"
CONCURRENCY = 6


def stamp(when: datetime) -> str:
    return when.astimezone(timezone.utc).strftime("%Y%m%d%H%M")


def tile_url(when: datetime, z: int, x: int, y: int) -> str:
    return TILE_URL.format(stamp=stamp(when), z=z, x=x, y=y)


def parse_latest(data: dict) -> datetime:
    valid = (data.get("meta") or {}).get("valid")
    if not valid:
        raise ValueError("no valid time in IEM n0q metadata")
    return datetime.fromisoformat(valid.replace("Z", "+00:00")).astimezone(timezone.utc)


async def fetch_latest(http: Http) -> tuple[datetime, bool]:
    """(time of the newest composite, stale)."""
    data, stale = await http.get_json(LATEST_URL)
    return parse_latest(data), stale


class TileCache:
    """LRU of decoded tiles keyed by (stamp, z, x, y)."""

    def __init__(self, maxsize: int = 600):
        self.maxsize = maxsize
        self._d: OrderedDict[tuple, Image.Image] = OrderedDict()

    def get(self, key: tuple) -> Image.Image | None:
        img = self._d.get(key)
        if img is not None:
            self._d.move_to_end(key)
        return img

    def put(self, key: tuple, img: Image.Image) -> None:
        self._d[key] = img
        self._d.move_to_end(key)
        while len(self._d) > self.maxsize:
            self._d.popitem(last=False)

    def __contains__(self, key: tuple) -> bool:
        return key in self._d

    def __len__(self) -> int:
        return len(self._d)


def decode(data: bytes) -> Image.Image:
    img = Image.open(io.BytesIO(data))
    img.load()
    return clean_tile(img)


async def fetch_tiles(
    http: Http, when: datetime, z: int, keys: list[tuple[int, int]], cache: TileCache,
    sem: asyncio.Semaphore | None = None,
) -> tuple[dict[tuple[int, int], Image.Image | None], int]:
    """Tiles for one frame, from the cache when possible. Returns ({(x, y): tile or None}, failures).

    Failed tiles come back as None (drawn transparent) and aren't cached, so they're retried next time.
    """
    sem = sem or asyncio.Semaphore(CONCURRENCY)
    st = stamp(when)
    out: dict[tuple[int, int], Image.Image | None] = {}
    failures = 0

    async def one(x: int, y: int) -> None:
        nonlocal failures
        key = (st, z, x, y)
        hit = cache.get(key)
        if hit is not None:
            out[(x, y)] = hit
            return
        async with sem:
            try:
                img = decode(await http.get_bytes(tile_url(when, z, x, y)))
            except (FetchError, UnidentifiedImageError, OSError, ValueError):
                out[(x, y)] = None
                failures += 1
                return
        cache.put(key, img)
        out[(x, y)] = img

    await asyncio.gather(*(one(x, y) for x, y in keys))
    return out, failures
