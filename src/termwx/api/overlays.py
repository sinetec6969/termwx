"""The radar map's SPC and storm-report overlays, fetched at most every couple of minutes
and shared by everything that draws them (one feed per process)."""

from __future__ import annotations

import asyncio
import time

from .. import overlays as O
from . import lsr, spc
from .http import FetchError

TTL = 120.0
ERRORS = (FetchError, ValueError, KeyError, TypeError)
FETCHERS = {"outlook": spc.fetch_outlook, "mds": spc.fetch_mds, "reports": lsr.fetch_reports}


class OverlayFeed:
    def __init__(self) -> None:
        self._data: dict[str, list] = {}
        self._at: dict[str, float] = {}
        self._locks = {k: asyncio.Lock() for k in FETCHERS}
        self.errors: dict[str, str] = {}

    async def _one(self, http, layer: str) -> None:
        async with self._locks[layer]:
            if time.monotonic() - self._at.get(layer, -TTL) < TTL:
                return
            try:
                self._data[layer] = await FETCHERS[layer](http)
                self.errors.pop(layer, None)
            except ERRORS as e:
                self.errors[layer] = str(e)  # keep showing the last good copy, if any
            self._at[layer] = time.monotonic()

    async def get(self, http, layers) -> O.Overlays:
        want = [k for k in FETCHERS if k in layers]
        await asyncio.gather(*(self._one(http, k) for k in want))
        return O.Overlays(
            outlook=self._data.get("outlook", []) if "outlook" in layers else [],
            mds=self._data.get("mds", []) if "mds" in layers else [],
            reports=self._data.get("reports", []) if "reports" in layers else [],
        )
