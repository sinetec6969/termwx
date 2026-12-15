"""Storm Prediction Center: the day 1 categorical outlook (from SPC) and the mesoscale
discussions in effect (from the Iowa Environmental Mesonet's copy, which has polygons). No key."""

from __future__ import annotations

from .. import overlays as O
from .http import Http

OUTLOOK_URL = "https://www.spc.noaa.gov/products/outlook/day1otlk_cat.lyr.geojson"
MD_URL = "https://mesonet.agron.iastate.edu/api/1/nws/spc_mcd.geojson"


async def fetch_outlook(http: Http) -> list[O.Outlook]:
    data, _ = await http.get_json(OUTLOOK_URL, cache=False)  # yesterday's outlook would mislead
    return O.parse_outlook(data)


async def fetch_mds(http: Http) -> list[O.Discussion]:
    data, _ = await http.get_json(MD_URL, cache=False)
    return O.parse_mds(data)
