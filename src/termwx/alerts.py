"""Alert logic shared by the TUI and the web hub: merging NWS + demo + SWPC space-weather
alerts, which ones are worth a notification, and whether the alert feed is healthy."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from . import units as U
from .api import nws, swpc
from .demo import demo_alerts
from .models import Alert, AlertsResult, SpaceWeather

STALE_AFTER = timedelta(minutes=10)  # no good answer from the NWS this long: say alerts may be missing
OUTAGE_NOTIFY_AFTER = timedelta(minutes=15)  # …and this long: tell the phones
URGENT_EVENTS = frozenset({"Tornado Warning", "Extreme Wind Warning", "Tornado Emergency", "Flash Flood Emergency"})
QUIET_ACTIONS = frozenset({"CAN", "EXP"})  # VTEC actions that end a warning: nothing to announce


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


# ── what to announce ─────────────────────────────────────────────────────────
def vtec(a: Alert) -> tuple[str, str]:
    """(action, event key) from the alert's P-VTEC: ("NEW", "KGSP.TO.W.0012"); ("", "") without one."""
    parts = a.vtec.strip("/").split(".")
    if len(parts) >= 6 and parts[0] in ("O", "T", "E", "X"):
        return parts[1], ".".join(parts[2:6])
    return "", ""


def announce_key(a: Alert) -> str | None:
    """What makes an alert news: the warning itself (all its updates share a VTEC event key),
    plus anything that raises the stakes: a tornado now observed, a higher damage threat,
    or a warning reaching your point after being nearby. None: nothing to announce.
    """
    action, event = vtec(a)
    if action in QUIET_ACTIONS:
        return None
    where = "near" if a.is_nearby else "here"
    return "|".join((event or a.id, a.detection, a.damage, where))


def is_urgent(a: Alert) -> bool:
    return a.event in URGENT_EVENTS or a.damage in ("CATASTROPHIC", "DESTRUCTIVE") or a.detection == "OBSERVED"


def where_text(a: Alert, units: str = U.IMPERIAL) -> str:
    """"12 mi SSE of you" / "in your county" for a nearby warning; "" for one over you."""
    from .nearby import KM_PER_MI, compass

    if a.distance_km is not None and a.distance_km > 0 and a.bearing is not None:
        dist = f"{a.distance_km:.0f} km" if units == U.METRIC else f"{a.distance_km / KM_PER_MI:.0f} mi"
        out = f"{dist} {compass(a.bearing)} of you"
        return f"{out}, in your county" if a.in_county else out
    return "in your county" if a.in_county else ""


@dataclass
class Notice:
    """One notification: what a phone push or a desktop notification says."""

    title: str
    body: str
    tag: str
    urgent: bool


def notice(a: Alert, place: str, units: str = U.IMPERIAL) -> Notice:
    from .render import when_text

    where = where_text(a, units) or (f"covers {place}" if place else "")
    tags = " · ".join(t.title() for t in (a.detection, a.damage) if t and t != "RADAR INDICATED")
    lines = [" · ".join(x for x in (where, when_text(a)) if x)]
    if tags:
        lines.append(tags)
    if a.area:
        lines.append(a.area)
    action, event = vtec(a)
    title = f"⚠ {a.event}" + (" (update)" if action in ("CON", "EXT", "EXA", "EXB") else "")
    return Notice(title, "\n".join(x for x in lines if x), event or a.id, is_urgent(a))


def to_announce(alerts: list[Alert], already: set[str] | dict) -> list[tuple[str, Alert]]:
    """(key, alert) for each alert with news in it, worst first."""
    out, seen = [], set()
    for a in alerts:
        k = announce_key(a)
        if k is None or k in already or k in seen:
            continue
        if k.endswith("|near") and k[: -len("near")] + "here" in already:
            continue  # it was over you and was redrawn to pass by: not news
        seen.add(k)
        out.append((k, a))
    return out


# ── is the feed healthy? ─────────────────────────────────────────────────────
def health(ok_at: datetime | None, started: datetime, now: datetime | None = None) -> tuple[str, bool]:
    """(text, bad) about the alert feed: "checked 1 min ago", or a warning that alerts may be missing.

    ok_at is the last time the NWS answered (not a cached copy); started is when we began asking.
    """
    now = now or datetime.now().astimezone()
    since = ok_at or started
    gone = now - since
    if ok_at is not None and gone < STALE_AFTER:
        mins = int(gone.total_seconds() // 60)
        return ("checked just now" if mins < 1 else f"checked {mins} min ago"), False
    if gone < STALE_AFTER:
        return "checking…", False
    mins = int(gone.total_seconds() // 60)
    span = f"{mins // 60} h {mins % 60} min" if mins >= 60 else f"{mins} min"
    what = f"no answer from the NWS for {span}" if ok_at else f"no answer from the NWS in {span}"
    return f"⚠ {what}: alerts may be missing", True
