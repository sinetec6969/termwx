"""Local storm reports (tornado, hail, wind, flood) from the Iowa Environmental Mesonet. No key."""

from __future__ import annotations

from .. import overlays as O
from .http import Http

LSR_URL = "https://mesonet.agron.iastate.edu/geojson/lsr.geojson"
HOURS = 3


async def fetch_reports(http: Http, hours: int = HOURS) -> list[O.Report]:
    data, _ = await http.get_json(LSR_URL, {"hours": str(hours)}, cache=False)
    return O.parse_reports(data)
