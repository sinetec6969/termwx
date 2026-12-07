"""Alert merging shared by the TUI and the web hub: NWS + demo + SWPC space-weather alerts."""

from __future__ import annotations

from .api import nws, swpc
from .demo import demo_alerts
from .models import Alert, AlertsResult, SpaceWeather


def swpc_as_alerts(sw: SpaceWeather) -> list[Alert]:
    severity = {3: "Moderate", 4: "Severe", 5: "Extreme"}
    return [
        Alert(
            id=f"swpc-{m.product_id}-{m.issued.isoformat()}",
            event=f"Space Weather {m.scale}: {m.title.split(':', 1)[-1].strip()}",
            severity=severity.get(m.level, "Moderate"),
            headline=m.title,
            description=m.body,
            onset=m.issued.astimezone(),
            sender="NOAA Space Weather Prediction Center",
            source="SWPC",
        )
        for m in swpc.recent_major_messages(sw)
    ]


def merge(res: AlertsResult | None, space: SpaceWeather | None, demo: bool) -> tuple[list[Alert], AlertsResult | None]:
    """(every alert to show and announce, sorted worst first; the NWS result for the alerts panel)."""
    nws_alerts = list(res.alerts) if res else []
    extra = demo_alerts() if demo else []
    space_alerts = swpc_as_alerts(space) if space else []
    panel = AlertsResult(extra + nws_alerts, supported=True) if extra else res
    return nws.sort_alerts(extra + nws_alerts + space_alerts), panel
