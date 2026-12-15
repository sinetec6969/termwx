"""Template context for each web page, built from Hub state.

Glanceable things (current conditions, the hourly graph, the 3-day cards, alert and
verdict badges) become native HTML/SVG here. Dense panels reuse the TUI renderers
through richhtml, so the phone shows exactly what the terminal shows.
"""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from .. import alerts as AL
from .. import aviation as A
from .. import drone as D
from .. import moon, orbit, wmo
from .. import render as R
from .. import render_aviation as RA
from .. import render_drone as RD
from .. import render_sats as RS
from .. import units as U
from ..api import faa_notam
from ..hub import Hub
from ..scene import SceneState, render_scene
from .richhtml import pre, to_html

PAGES = ("now", "alerts", "aviation", "drone", "sats", "space", "radar", "settings")

# Which hub sections each page shows: the browser re-fetches a page when one of these changes.
PAGE_SECTIONS = {
    "now": ("location", "weather", "alerts", "settings"),
    "alerts": ("alerts", "discussion"),
    "aviation": ("aviation", "settings"),
    "drone": ("drone", "settings"),
    "sats": ("sats", "settings"),
    "space": ("space",),
    "radar": ("location", "settings"),
    "settings": ("settings", "location", "sats"),
}


def _tz(hub: Hub):
    tz = hub.location.timezone if hub.location else ""
    try:
        return ZoneInfo(tz) if tz else None
    except (KeyError, ValueError):
        return None


def iso(dt: datetime | None) -> str:
    """For <time data-ts>: the browser keeps "N min ago" ticking without a server round-trip."""
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt.astimezone(UTC).isoformat()


# ── shared chrome ────────────────────────────────────────────────────────────
def topbar(hub: Hub) -> dict:
    loc = hub.location
    now = R.local_now(loc.timezone) if loc else datetime.now().astimezone()
    w = hub.weather
    top = hub.all_alerts[0] if hub.all_alerts else None
    return {
        "label": loc.label if loc else "locating…",
        "coords": loc.coords if loc else "",
        "time": f"{now.strftime('%a %b %-d')} {R.hhmm(now)} {now.strftime('%Z')}",
        "favorite": bool(loc and hub.config.is_favorite(loc)),
        "units": hub.config.units,
        "temp": U.temp(w.current.temp, w.units) if w else "",
        "temp_color": U.temp_color(w.current.temp, w.units) if w else "",
        "glyph": wmo.glyph(w.current.code, w.current.is_day) if w else ("", ""),
        "errors": dict(hub.errors),
        "alerts_health": hub.alerts_health(),
        "alert": top and {
            "event": top.event, "color": R.alert_color(top), "when": R.when_text(top),
            "more": len(hub.all_alerts) - 1, "rank": top.rank, "where": AL.where_text(top, hub.config.units),
        },
        "stale": bool(w and w.stale),
    }


# ── now ──────────────────────────────────────────────────────────────────────
def now_page(hub: Hub, cols: int) -> dict:
    w = hub.weather
    ctx: dict = {"weather": w, "error": hub.errors.get("weather", "")}
    if w is None:
        return ctx
    c, u = w.current, w.units
    trend = w.pressure_forecast_change
    arrow = "↗" if trend > 0.7 else "↘" if trend < -0.7 else "→"
    uv_txt, uv_color = U.uv_label(c.uv)
    aqi_txt, aqi_color = U.aqi_label(w.aqi)
    gusty = c.wind_gust > c.wind_speed + 3
    mname, memoji, millum = moon.phase()
    today = w.today
    ctx.update(
        cond=wmo.condition(c.code).label,
        glyph=wmo.glyph(c.code, c.is_day),
        temp=round(c.temp),
        temp_unit="°F" if u == U.IMPERIAL else "°C",
        temp_color=U.temp_color(c.temp, u),
        feels=U.temp(c.feels_like, u), feels_color=U.temp_color(c.feels_like, u),
        hi=today and (U.temp(today.temp_max, u), U.temp_color(today.temp_max, u)),
        lo=today and (U.temp(today.temp_min, u), U.temp_color(today.temp_min, u)),
        precip_today=today.precip_prob if today else 0,
        metrics=[
            ("Wind", f"{U.wind_arrow(c.wind_dir)} {U.compass(c.wind_dir)} {U.speed(c.wind_speed, u)}"
                     + (f" g{round(c.wind_gust)}" if gusty else ""), ""),
            ("Humidity", f"{c.humidity:.0f}% · dew {U.temp(c.dew_point, u)}", ""),
            ("Pressure", f"{U.pressure(c.pressure, u)} {arrow} fcst", ""),
            ("UV", uv_txt, uv_color),
            ("Visibility", U.visibility(c.visibility, u), ""),
            ("AQI", aqi_txt, aqi_color),
            ("Cloud", f"{c.cloud_cover:.0f}%", ""),
            ("Precip", U.precip(c.precip, u) if c.precip else "none", "#6cb6ff" if c.precip else ""),
        ],
        sun=today and (R.hhmm(today.sunrise), R.hhmm(today.sunset)),
        moon=f"{memoji} {mname} {millum * 100:.0f}%",
        hourly=hourly_chart(hub),
        days=[
            {
                "dow": d.date.strftime("%a"), "date": d.date.strftime("%b %-d"),
                "glyph": wmo.glyph(d.code), "cond": wmo.condition(d.code).label,
                "hi": U.temp(d.temp_max, u), "hi_c": U.temp_color(d.temp_max, u),
                "lo": U.temp(d.temp_min, u), "lo_c": U.temp_color(d.temp_min, u),
                "chance": round(d.precip_prob), "rain": U.precip(d.precip_sum, u) if d.precip_sum else "",
                "wind": U.speed(d.wind_max, u), "uv": U.uv_label(d.uv_max),
            }
            for d in w.days[1:4]
        ],
        fetched=iso(w.fetched_at),
        stale=w.stale,
        summary=summary_cards(hub, cols),
        scene=(scene_frames(hub, cols, 0, 1) or [""])[0],  # first sky frame, before the script takes over
    )
    return ctx


def hourly_chart(hub: Hub, hours: int = 24) -> dict | None:
    """Geometry for the inline SVG: temperature line + area, precip-chance bars, labels."""
    w = hub.weather
    hrs = w.hours[:hours] if w else []
    if len(hrs) < 2:
        return None
    u = w.units
    col, top, temp_h, rain_h = 24, 30, 80, 26
    width = col * len(hrs)
    temps = [h.temp for h in hrs]
    lo, hi = min(temps), max(temps)
    span = (hi - lo) or 1
    pts = []
    for i, h in enumerate(hrs):
        x = i * col + col / 2
        y = top + (1 - (h.temp - lo) / span) * temp_h
        pts.append((round(x, 1), round(y, 1)))
    rain_y = top + temp_h + 34
    step = 3
    labels = []
    for i, h in enumerate(hrs):
        if i % step:
            continue
        day = next((d for d in w.days if d.date == h.time.date()), None)
        is_day = day.sunrise <= h.time < day.sunset if day and day.sunrise and day.sunset else 6 <= h.time.hour < 20
        labels.append({
            "x": pts[i][0], "y": pts[i][1],
            "temp": U.temp(h.temp, u), "color": U.temp_color(h.temp, u),
            "time": "now" if i == 0 else (R.hhmm(h.time, short=True) if h.time.hour else h.time.strftime("%a")),
            "midnight": h.time.hour == 0 and i > 0,
            "glyph": wmo.glyph(h.code, is_day),
        })
    bars = [
        {"x": i * col + 3, "h": round(h.precip_prob / 100 * rain_h, 1), "w": col - 6,
         "color": "#3d9df3" if h.precip_prob >= 60 else "#6cb6ff" if h.precip_prob >= 30 else "#30363d"}
        for i, h in enumerate(hrs)
    ]
    stops = [(round(i / (len(hrs) - 1) * 100, 1), U.temp_color(h.temp, u)) for i, h in enumerate(hrs)]
    peak = max(hrs, key=lambda h: h.precip_prob)
    line = " ".join(f"{x},{y}" for x, y in pts)
    return {
        "width": width, "height": rain_y + rain_h + 22, "line": line,
        "area": f"{pts[0][0]},{top + temp_h + 4} {line} {pts[-1][0]},{top + temp_h + 4}",
        "labels": labels, "bars": bars, "rain_y": rain_y, "rain_h": rain_h, "stops": stops,
        "legend": (f"peaks {peak.precip_prob:.0f}% at {R.hhmm(peak.time, short=True)}" if peak.precip_prob >= 20
                   else f"dry next {len(hrs)}h"),
    }


def summary_cards(hub: Hub, cols: int) -> dict:
    """The right-hand column of the TUI dashboard, as compact cards linking to each page."""
    now = A.utcnow()
    av = hub.aviation
    out: dict = {}
    m = av.metar
    out["aviation"] = {
        "icao": av.station.icao if av.station else "",
        "cat": A.metar_category(m) if m else "",
        "cat_color": RA.cat_color(A.metar_category(m)) if m else "",
        "html": to_html(RA.aviation_summary(av, cols, hub.config.units, now), cols),
    }
    r = hub.drone
    out["drone"] = r and {
        "verdict": r.verdict, "color": RD.STATUS_COLORS.get(r.verdict, R.DIM),
        "problems": [f"{i.label}: {i.value}" for i in r.problems[:3]],
        "window": RD.window_text(r),
    }
    st = hub.sats
    snow = RS.utcnow()
    nxt = []
    for sat in st.catalog.satellites:
        passes = st.passes.get(sat.norad, [])
        cur = RS.current_pass(passes, snow)
        p = cur or RS.next_pass(passes, snow)
        if p:
            nxt.append((p.aos, sat, p, cur is not None))
    nxt.sort(key=lambda t: t[0])
    out["sats"] = [
        {"name": sat.short_name, "up": up, "until": RS.until(p.aos if not up else p.los, snow),
         "max_el": round(p.max_el), "color": RS.el_color(p.max_el)}
        for _, sat, p, up in nxt[:4]
    ]
    sw = hub.space
    if sw:
        kp = sw.kp_now
        out["space"] = {
            "kp": f"{kp.kp:.1f}" if kp else "--", "kp_color": R.kp_color(kp.kp) if kp else R.DIM,
            "scales": [("R", sw.r_now), ("S", sw.s_now), ("G", sw.g_now)],
            "muf": f"{sw.hf.muf:.1f}" if sw.hf and sw.hf.muf else "",
        }
    return out


def scene_frames(hub: Hub, cols: int, start: int, n: int, rows: int = 9) -> list[str]:
    w = hub.weather
    if w is None:
        return []
    c = w.current
    state = SceneState.from_weather(c.code, c.is_day, c.wind_speed, c.wind_dir, c.cloud_cover, w.units)
    width = max(20, cols)
    return [str(to_html(render_scene(state, width, rows, start + i), width)) for i in range(n)]


# ── alerts ───────────────────────────────────────────────────────────────────
def alerts_page(hub: Hub, cols: int) -> dict:
    res = hub.alerts_result
    if res is None:
        empty = "checking alerts…"
    elif not res.supported:
        empty = "NWS alerts cover US locations only"
    elif res.error and not res.alerts:
        empty = f"alerts unavailable: {res.error}"
    else:
        empty = "✓ No active NWS watches, warnings or advisories"
    if res is not None and res.supported and not res.alerts and hub.config.nearby_mi > 0:
        empty = f"✓ No active NWS alerts here, and no storm warnings within {hub.config.nearby_mi:g} mi"
    alerts = [
        {
            "id": a.id, "event": a.event, "severity": a.severity, "color": R.alert_color(a),
            "when": R.when_text(a), "headline": a.headline, "description": a.description,
            "instruction": a.instruction, "urgency": a.urgency, "certainty": a.certainty,
            "sender": a.sender, "area": a.area, "source": a.source,
            "where": AL.where_text(a, hub.config.units),
            "tags": [t.title() for t in (a.detection, a.damage) if t],
        }
        for a in hub.all_alerts
    ]
    disc = hub.discussion
    health, bad = hub.alerts_health()
    return {
        "alerts": alerts, "empty": empty, "stale": bool(res and res.stale),
        "health": health, "health_bad": bad, "nearby_mi": hub.config.nearby_mi,
        "nearby_choices": [0, 10, 25, 50], "push": hub.push is not None,
        "fetched": iso(res.fetched_at) if res else "",
        "disc": disc and {
            "office": disc.office, "issued": iso(disc.issued), "stale": disc.stale,
            "sections": sorted(disc.sections, key=lambda s: not s.key.startswith("AVIATION")),
            "text": disc.text,
        },
        "disc_error": hub.discussion_error,
    }


# ── aviation ─────────────────────────────────────────────────────────────────
def aviation_page(hub: Hub, cols: int) -> dict:
    now = A.utcnow()
    av, units = hub.aviation, hub.config.units
    st = av.station
    label, heading = hub.runway

    def section(title: str, note: str, rows: list, empty: str) -> dict:
        return {"title": title, "note": note, "rows": rows, "empty": empty}

    def rows(items, card, detail) -> list:
        return [{"summary": to_html(card(x, now), cols), "detail": pre(detail(x, now), cols)} for x in items]

    hazards = A.relevant_hazards(av.hazards.data.items, now) if av.hazards.data else []
    tfrs = A.relevant_tfrs(av.tfrs.data, now) if av.tfrs.data else []
    pireps = A.recent_pireps(av.pireps.data, now) if av.pireps.data else []
    lists = [
        section(f"Advisories within {A.HAZARD_NEAR_NM} NM", "⚠ cached" if av.hazards.stale else "",
                rows(hazards, RA.hazard_card, RA.hazard_detail),
                "loading…" if not av.hazards.loaded else (av.hazards.error or "none in effect")),
        section(f"TFRs within {A.TFR_NEAR_NM} NM", "⚠ cached" if av.tfrs.stale else "",
                rows(tfrs, RA.tfr_card, RA.tfr_detail),
                "loading…" if not av.tfrs.loaded else (av.tfrs.error or "none published")),
    ]
    if faa_notam.configured():
        lists.append(section(f"NOTAMs · {st.icao if st else '--'}", "⚠ cached" if av.notams.stale else "",
                             rows(av.notams.data or [], RA.notam_line, RA.notam_detail),
                             "loading…" if not av.notams.loaded else (av.notams.error or "none in effect")))
    lists.append(section(f"PIREPs · {A.PIREP_RADIUS_NM} NM · {A.PIREP_MAX_AGE_H}h", "⚠ cached" if av.pireps.stale else "",
                         rows(pireps, RA.pirep_line, RA.pirep_detail),
                         "loading…" if not av.pireps.loaded else (av.pireps.error or "no recent reports")))
    notes = []
    if not faa_notam.configured():
        notes.append(f"NOTAMs: {faa_notam.status()}")
    hz = av.hazards.data
    if hz and hz.errors:
        notes.append("Partial advisories: " + "; ".join(hz.errors))
    return {
        "station": st,
        "choice_error": av.choice.error if av.choice and not st else "",
        "explicit": hub.config.aviation_station,
        "header": pre(RA.station_header(av, units, now), cols),
        "metar": pre(RA.metar_panel(av, units, cols, now), cols) if st else "",
        "derived": pre(RA.derived_panel(av, label, heading, now), cols) if st else "",
        "taf": pre(RA.taf_panel(av.taf, bool(st and st.has_taf), now), cols) if st else "",
        "winds": pre(RA.winds_panel(av.winds, now), cols),
        "lists": lists,
        "runway": {"label": label, "heading": heading, "auto": hub._runway_auto, "ends": hub.runway_ends()},
        "notes": notes,
        "disclaimer": RA.DISCLAIMER,
        "notams": faa_notam.configured(),
    }


# ── drone ────────────────────────────────────────────────────────────────────
def drone_page(hub: Hub, cols: int) -> dict:
    r, loc = hub.drone, hub.location
    lim = hub.config.drone
    checks = [] if r is None else [
        {"summary": to_html(RD.check_line(i, cols), cols), "detail": pre(RD.check_detail(i), cols),
         "color": RD.STATUS_COLORS.get(i.status, R.DIM)}
        for i in r.items
    ]
    manual = []
    for m in D.MANUAL_ITEMS:
        ticked = m.id in hub.drone_ticks
        note = _notam_note(hub) if m.id == "notams" else ""
        manual.append({"id": m.id, "label": m.label, "rule": m.rule, "ticked": ticked,
                       "detail": pre(RD.manual_detail(m, ticked, note), cols)})
    return {
        "r": r,
        "verdict": r.verdict if r else "",
        "verdict_color": RD.STATUS_COLORS.get(r.verdict, R.DIM) if r else R.DIM,
        "header": pre(RD.screen_header(r, loc.label if loc else ""), cols),
        "checks": checks, "manual": manual,
        "window_hours": lim.window_hours, "altitude_ft": lim.altitude_ft, "max_alt": D.MAX_ALTITUDE_FT,
        "disclaimer": RD.DISCLAIMER,
    }


def _notam_note(hub: Hub) -> str:
    if not faa_notam.configured():
        return "NOTAMs: " + faa_notam.status()
    av = hub.aviation
    if av.notams.error:
        return f"NOTAMs: {av.notams.error}"
    if av.notams.data is not None and av.station:
        return f"{len(av.notams.data)} NOTAMs at {av.station.icao} (FAA NMS) — see the Aviation page."
    return ""


# ── satellites ───────────────────────────────────────────────────────────────
def sats_page(hub: Hub, cols: int) -> dict:
    st, now = hub.sats, RS.utcnow()
    loc = hub.location
    out = []
    if loc is not None:
        obs = RS.observer(st)
        looks = {s.norad: orbit.look(s, obs, now) for s in st.catalog.satellites}
        sats = sorted(st.catalog.satellites, key=lambda s: RS.sort_key(s, st, now, looks[s.norad]))
        for s in sats:
            lk = looks[s.norad]
            out.append({
                "norad": s.norad,
                "summary": to_html(RS.list_line(s, st, now, lk), cols),
                "detail": pre(RS.detail(s, st, now, lk, 0), cols),
                "up": lk is not None and lk.el > 0,
            })
    return {
        "header": pre(RS.screen_header(st, loc.label if loc else "", now), cols),
        "sats": out, "missing": hub.sat_missing, "updating": st.updating,
        "error": st.catalog.error,
    }


# ── space ────────────────────────────────────────────────────────────────────
def space_page(hub: Hub, cols: int) -> dict:
    sw = hub.space
    if sw is None:
        return {"sw": None, "error": hub.errors.get("space", "")}
    kp = sw.kp[-56:]  # last week, 3-hour bins
    bars = [{"x": i * 10, "h": round(p.kp / 9 * 90, 1), "color": R.kp_color(p.kp), "kind": p.kind,
             "label": f"{p.time.astimezone().strftime('%a %-I%p')} Kp {p.kp:.1f} ({p.kind})",
             "day": p.time.astimezone().strftime("%a") if p.time.astimezone().hour < 3 else ""}
            for i, p in enumerate(kp)]
    return {
        "sw": sw,
        "summary": pre(R.space_panel(sw, cols), cols),
        "kp": {"bars": bars, "width": len(bars) * 10},
        "speed": _spark(sw.speed_history),
        "bz": _spark(sw.bz_history, symmetric=True),
        "messages": [{"when": iso(m.issued), "title": m.title, "body": m.body, "color": R.message_color(m)}
                     for m in sw.messages[:40]],
        "stale": sw.stale, "fetched": iso(sw.fetched_at),
    }


def _spark(values: list[float], symmetric: bool = False, w: int = 300, h: int = 60) -> dict | None:
    vals = [v for v in values if v is not None]
    if len(vals) < 2:
        return None
    if symmetric:
        m = max(10.0, max(abs(v) for v in vals))
        lo, hi = -m, m
    else:
        lo, hi = min(vals), max(vals)
    span = (hi - lo) or 1
    pts = " ".join(f"{i / (len(vals) - 1) * w:.1f},{(1 - (v - lo) / span) * h:.1f}" for i, v in enumerate(vals))
    return {"points": pts, "w": w, "h": h, "lo": lo, "hi": hi, "last": vals[-1],
            "zero": (1 - (0 - lo) / span) * h if symmetric else None}


# ── settings ─────────────────────────────────────────────────────────────────
def settings_page(hub: Hub, cols: int) -> dict:
    cfg = hub.config
    return {
        "location": hub.location, "favorites": cfg.favorites, "units": cfg.units,
        "airport": cfg.aviation_station, "sats": cfg.sats, "missing": hub.sat_missing,
        "is_favorite": bool(hub.location and cfg.is_favorite(hub.location)),
        "config_path": str(cfg.path), "demo": hub.demo_alert,
    }


BUILDERS = {
    "now": now_page, "alerts": alerts_page, "aviation": aviation_page, "drone": drone_page,
    "sats": sats_page, "space": space_page, "settings": settings_page,
    "radar": lambda hub, cols: {"location": hub.location},
}


def page(hub: Hub, name: str, cols: int) -> dict:
    ctx = BUILDERS[name](hub, cols)
    ctx["page"] = name
    ctx["cols"] = cols
    return ctx

