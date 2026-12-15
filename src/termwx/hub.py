"""Headless termwx: the same data, refresh cycle and controls as the TUI, with no Textual.

The web server (`termwx web`) runs one Hub and every connected browser shares it.
Each loader mirrors its `TermWx.load_*` counterpart in app.py: the same API calls,
the same guards against results for a place we've since left, and the same rule that
one failing product never takes the others down. Listeners hear which *sections*
changed (`subscribe`) and re-read whatever they show.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path

from . import alerts as AL
from . import aviation as A
from . import drone as D
from . import orbit
from . import units as U
from .api import awc, faa_notam, faa_tfr, geo, nws, openmeteo, swpc
from .api import sats as S
from .api.http import FetchError, Http
from .api.overlays import OverlayFeed
from .api.placefiles import PlacefileFeed
from .aviation_models import AviationResult, StationChoice
from .config import Config
from .demo import demo_alerts, demo_tfr
from .models import (
    Alert,
    AlertsResult,
    ForecastDiscussion,
    Location,
    SpaceWeather,
    Weather,
)
from .nearby import KM_PER_MI
from .sat_models import Catalog, SatState
from .schedule import (
    AFD_EVERY,
    ALERTS_EVERY,
    HAZARDS_EVERY,
    METAR_EVERY,
    PASSES_EVERY,
    SATS_CHECK_EVERY,
    SPACE_EVERY,
    TAF_EVERY,
    WEATHER_EVERY,
    WINDS_EVERY,
)

log = logging.getLogger("termwx.hub")

AV_ERRORS = (FetchError, KeyError, TypeError, ValueError, IndexError)
SAT_ERRORS = AV_ERRORS
TICK_EVERY = 30  # re-score the drone checklist; twilight and the window move with the clock

# What a listener can be told changed.
SECTIONS = ("location", "weather", "alerts", "space", "aviation", "discussion", "drone", "sats", "settings",
            "radar")


class Hub:
    def __init__(
        self,
        config: Config,
        http: Http | None = None,
        location_query: str | None = None,
        demo_alert: bool = False,
        save_config: bool = True,
        sat_cache: Path | None = None,
    ):
        self.config = config
        self.http = http or Http()
        self.radar_overlays = OverlayFeed()  # SPC outlook / discussions and storm reports for the radar map
        self.radar_placefiles = PlacefileFeed()  # GRLevelX placefiles ([[radar.placefiles]])
        self.location_query = location_query
        self.demo_alert = demo_alert
        self.save_config = save_config
        self.location: Location | None = None
        self.weather: Weather | None = None
        self.alerts_result: AlertsResult | None = None
        self.panel_alerts: AlertsResult | None = None  # NWS (+ demo) only, as the alerts panel shows them
        self.all_alerts: list[Alert] = []  # NWS + demo + SWPC, worst first
        self.alerts_ok_at: datetime | None = None  # the NWS last answered (not a cached copy)
        self.alerts_started = datetime.now().astimezone()  # first asked, for this location
        self._outage_pushed = False
        self.push = None  # web.push.PushService when phones can be notified (set by the web server)
        self._push_tasks: set[asyncio.Task] = set()
        self.space: SpaceWeather | None = None
        self.errors: dict[str, str] = {}
        self.aviation = AviationResult()
        self.discussion: ForecastDiscussion | None = None
        self.discussion_error = ""
        self.office: str | None = None
        self._office_loc: Location | None = None
        self.runway: tuple[str, int | None] = ("", None)
        self._runway_auto = True
        self.drone: D.GoNoGo | None = None
        self.drone_ticks: set[str] = set()
        self.sat_cache = sat_cache or S.cache_path()
        self.sats = SatState(min_el=config.sats.min_elevation, refresh_hours=config.sats.tle_refresh_hours)
        self._sat_attempt = None
        self._sat_all = Catalog()
        self.sat_missing: list[str] = []
        self.revs: dict[str, int] = dict.fromkeys(SECTIONS, 0)
        self._listeners: set[asyncio.Queue] = set()
        self._jobs: dict[str, asyncio.Task] = {}
        self._loops: list[asyncio.Task] = []

    # ── lifecycle ────────────────────────────────────────────────────────────
    async def start(self, loops: bool = True) -> None:
        cached = S.load_cache(self.sat_cache)
        if cached:
            self._set_catalog(cached)
        self._run("sats", lambda: self.load_sats(startup=True))
        self._run("startup", self.startup)
        if loops:
            for every, fn in (
                (WEATHER_EVERY, lambda: self._run("weather", self.load_weather)),
                (ALERTS_EVERY, lambda: self._run("alerts", self.load_alerts)),
                (SPACE_EVERY, lambda: self._run("space", self.load_space)),
                (METAR_EVERY, self._metar_due),
                (TAF_EVERY, lambda: self._run("av-taf", self.load_taf)),
                (HAZARDS_EVERY, self._refresh_hazards),
                (WINDS_EVERY, lambda: self._run("av-winds", self.load_winds)),
                (AFD_EVERY, lambda: self._run("afd", self.load_discussion)),
                (SATS_CHECK_EVERY, self._sats_due),
                (PASSES_EVERY, lambda: self._run("sat-passes", self.recompute_passes)),
                (TICK_EVERY, self._drone_changed),
            ):
                self._loops.append(asyncio.create_task(self._every(every, fn)))

    async def stop(self) -> None:
        tasks = self._loops + list(self._jobs.values())
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        if self._push_tasks:  # let notifications already on their way finish
            await asyncio.wait(list(self._push_tasks), timeout=10)
        self._loops.clear()
        self._jobs.clear()
        await self.http.aclose()

    async def settle(self, timeout: float = 30) -> None:
        """Wait until no loader is running (tests, and `refresh` callers that want the result)."""
        async def drain():
            while True:
                pending = [t for t in self._jobs.values() if not t.done()]
                if not pending:
                    return
                await asyncio.gather(*pending, return_exceptions=True)
        await asyncio.wait_for(drain(), timeout)

    async def _every(self, seconds: float, fn: Callable[[], object]) -> None:
        while True:
            await asyncio.sleep(seconds)
            try:
                fn()
            except Exception:  # a scheduling bug must not stop the cycle
                log.exception("periodic job failed")

    def _run(self, group: str, fn: Callable[[], Awaitable[None]]) -> asyncio.Task:
        """Start `fn` as the only job in `group`, cancelling the one already there (Textual's exclusive worker)."""
        old = self._jobs.get(group)
        if old is not None and not old.done():
            old.cancel()
        task = asyncio.create_task(self._guard(group, fn))
        self._jobs[group] = task
        return task

    async def _guard(self, group: str, fn: Callable[[], Awaitable[None]]) -> None:
        try:
            await fn()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # keep the server alive; the error shows up in the topbar
            log.exception("%s failed", group)
            self.errors[group] = str(e) or e.__class__.__name__
            self._changed("location")

    # ── change notification ──────────────────────────────────────────────────
    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=64)
        self._listeners.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._listeners.discard(q)

    def _changed(self, *sections: str) -> None:
        for s in sections:
            self.revs[s] += 1
        for q in list(self._listeners):
            for s in sections:
                with contextlib.suppress(asyncio.QueueFull):  # a stalled client just misses a beat
                    q.put_nowait((s, self.revs[s]))

    def _save(self) -> None:
        if self.save_config:
            try:
                self.config.save()
            except OSError as e:
                self.errors["config"] = f"could not save settings: {e}"

    # ── location ─────────────────────────────────────────────────────────────
    async def startup(self) -> None:
        loc: Location | None = None
        try:
            if self.location_query:
                results = await geo.search(self.http, self.location_query)
                loc = results[0] if results else None
            if loc is None:
                loc = self.config.location
            if loc is None:
                loc = await geo.autolocate(self.http)
        except FetchError as e:
            self.errors["location"] = str(e)
            self._changed("location")
            return
        self.set_location(loc)

    async def search(self, text: str) -> list[Location]:
        return await geo.search(self.http, text)

    def set_location(self, loc: Location) -> None:
        changed = not loc.same_place(self.location)
        self.location = loc
        self.errors.pop("location", None)
        self.config.location = loc
        self._save()
        if changed:
            self.weather = None
            self.alerts_result = self.panel_alerts = None
            self.all_alerts = []
            self.alerts_ok_at, self.alerts_started = None, datetime.now().astimezone()
            self._outage_pushed = False
            self.discussion, self.discussion_error = None, ""
            self.drone_ticks.clear()
            self._reset_aviation()
            self.sats.passes, self.sats.computed_at = {}, None
            self._changed("weather", "alerts", "discussion", "sats")
        self.sats.lat, self.sats.lon, self.sats.tz = loc.lat, loc.lon, loc.timezone
        self._changed("location")
        self._run("sat-passes", self.recompute_passes)
        self._run("weather", self.load_weather)
        self._run("alerts", self.load_alerts)
        self._run("space", self.load_space)
        if changed or self.aviation.choice is None:
            self._run("av-station", self.resolve_station)
        else:
            self.refresh_aviation()
        self._run("afd", self.load_discussion)

    async def autolocate(self) -> Location:
        loc = await geo.autolocate(self.http)
        self.set_location(loc)
        return loc

    def toggle_favorite(self) -> bool | None:
        if not self.location:
            return None
        added = self.config.toggle_favorite(self.location)
        self._save()
        self._changed("settings", "location")
        return added

    def set_units(self, units: str) -> None:
        if units not in (U.IMPERIAL, U.METRIC) or units == self.config.units:
            return
        self.config.units = units
        self._save()
        self._changed("settings", "location", "aviation", "drone", "sats")
        self._run("weather", self.load_weather)

    def refresh(self) -> None:
        self._run("weather", self.load_weather)
        self._run("alerts", self.load_alerts)
        self._run("space", self.load_space)
        self.refresh_aviation()
        self._run("afd", self.load_discussion)

    # ── weather, alerts, space ───────────────────────────────────────────────
    async def load_weather(self) -> None:
        loc = self.location
        if loc is None:
            return
        try:
            w = await openmeteo.fetch_weather(self.http, loc, self.config.units)
        except (FetchError, KeyError, ValueError) as e:
            self.errors["weather"] = str(e)
            self._changed("weather", "location")
            return
        if not loc.same_place(self.location):
            return
        self.errors.pop("weather", None)
        self.weather = w
        self._changed("weather", "location")
        self._drone_changed()

    async def load_alerts(self) -> None:
        loc = self.location
        if loc is None:
            return
        res = await nws.fetch_alerts(self.http, loc, self.config.nearby_mi * KM_PER_MI)
        if not loc.same_place(self.location):
            return
        self.alerts_result = res
        self._alerts_health(res)
        self.refresh_alerts()

    def _alerts_health(self, res: AlertsResult) -> None:
        """Track when the NWS last answered; log failures and tell the phones about a long outage."""
        now = datetime.now().astimezone()
        if not res.supported:
            return
        if not res.stale and not res.error:
            if self._outage_pushed:
                log.info("NWS alerts reachable again")
                self._push(AL.Notice("termwx: NWS alerts are back", "Alerts are updating again.", "termwx-outage",
                                     False))
            self.alerts_ok_at, self._outage_pushed = now, False
            return
        log.warning("NWS alerts: %s", res.error or "no answer; showing the last copy")
        gone = now - (self.alerts_ok_at or self.alerts_started)
        if gone >= AL.OUTAGE_NOTIFY_AFTER and not self._outage_pushed:
            self._outage_pushed = True
            text, _ = AL.health(self.alerts_ok_at, self.alerts_started, now)
            self._push(AL.Notice("termwx can't reach the NWS", text.lstrip("⚠ ") + ". Check another source.",
                                 "termwx-outage", True))

    def set_nearby(self, miles: float) -> None:
        self.config.nearby_mi = max(0.0, min(100.0, float(miles)))
        self._save()
        self._changed("settings", "alerts")
        self._run("alerts", self.load_alerts)

    def alerts_health(self) -> tuple[str, bool]:
        return AL.health(self.alerts_ok_at, self.alerts_started)

    def _announce(self) -> None:
        """Push new warnings (and upgrades of old ones) to subscribed phones."""
        push = self.push
        if push is None or not push.subscriptions:
            return  # nothing marked sent: a phone that subscribes later still hears about what's active
        new = AL.to_announce(self.all_alerts, push.sent)
        if not new:
            return
        place = self.location.name if self.location else ""
        notices = [AL.notice(a, place, self.config.units) for _, a in new[:5]]
        if len(new) > 5:
            notices.append(AL.Notice(f"⚠ {len(new) - 5} more alerts", "Open termwx for the rest.", "termwx-more",
                                     False))
        push.mark_sent(k for k, _ in new)
        for n in notices:
            self._push(n)

    def _push(self, notice: AL.Notice) -> None:
        if self.push is None:
            return
        task = asyncio.create_task(self.push.send(notice))
        self._push_tasks.add(task)
        task.add_done_callback(self._push_tasks.discard)

    async def load_space(self) -> None:
        loc = self.location
        lat, lon = (loc.lat, loc.lon) if loc else (0.0, 0.0)
        try:
            sw = await swpc.fetch_space(self.http, lat, lon)
        except FetchError as e:
            self.errors["space"] = str(e)
            self._changed("space")
            return
        self.errors.pop("space", None)
        self.space = sw
        self._changed("space")
        self.refresh_alerts()

    def refresh_alerts(self) -> None:
        self.all_alerts, self.panel_alerts = AL.merge(self.alerts_result, self.space, self.demo_alert)
        self._changed("alerts")
        self._drone_changed()
        self._announce()

    async def load_discussion(self) -> None:
        loc = self.location
        if loc is None:
            return
        try:
            if self.office is None or not loc.same_place(self._office_loc):
                self.office = await nws.fetch_office(self.http, loc)
                self._office_loc = loc
            if self.office is None:
                disc, err = None, "not available outside NWS coverage"
            else:
                disc, err = await nws.fetch_discussion(self.http, self.office, self.discussion), ""
        except AV_ERRORS as e:
            disc, err = self.discussion, str(e) or e.__class__.__name__
            if disc is not None:
                disc.stale = True
        if not loc.same_place(self.location):
            return
        self.discussion, self.discussion_error = disc, err
        self._changed("discussion")

    # ── aviation ─────────────────────────────────────────────────────────────
    def _reset_aviation(self) -> None:
        self.aviation = AviationResult()
        self.runway, self._runway_auto = ("", None), True
        self._aviation_changed()

    async def resolve_station(self) -> None:
        loc = self.location
        if loc is None:
            return
        explicit = self.config.aviation_station or None
        try:
            choice = await awc.choose_station(self.http, loc.lat, loc.lon, explicit)
        except AV_ERRORS as e:
            choice = StationChoice(None, "explicit" if explicit else "auto", error=str(e) or e.__class__.__name__,
                                   retryable=True)
        if not loc.same_place(self.location) or explicit != (self.config.aviation_station or None):
            return
        self.aviation = AviationResult(choice=choice, notam_status=faa_notam.status())
        self.runway, self._runway_auto = ("", None), True
        self._aviation_changed()
        self._load_aviation_products()

    def refresh_aviation(self) -> None:
        choice = self.aviation.choice
        if choice is None or (choice.station is None and choice.retryable):
            self._run("av-station", self.resolve_station)
            return
        self._load_aviation_products()

    def _load_aviation_products(self) -> None:
        self._run("av-metar", self.load_metar)
        self._run("av-taf", self.load_taf)
        self._refresh_hazards()
        self._run("av-winds", self.load_winds)

    def _metar_due(self) -> None:
        choice = self.aviation.choice
        if choice is not None and choice.station is None and choice.retryable:
            self._run("av-station", self.resolve_station)
        else:
            self._run("av-metar", self.load_metar)

    def _refresh_hazards(self) -> None:
        self._run("av-pirep", self.load_pireps)
        self._run("av-hazards", self.load_hazards)
        self._run("av-tfr", self.load_tfrs)
        self._run("av-notam", self.load_notams)

    def _aviation_ref(self) -> tuple[float, float] | None:
        st = self.aviation.station
        if st:
            return st.lat, st.lon
        return (self.location.lat, self.location.lon) if self.location else None

    async def _fetch_into(self, av: AviationResult, attr: str, fetch) -> bool:
        feed = getattr(av, attr)
        try:
            data, stale = await fetch()
        except AV_ERRORS as e:
            if av is self.aviation:
                feed.fail(str(e) or e.__class__.__name__)
                self._aviation_changed()
            return False
        if av is not self.aviation:
            return False
        feed.ok(data, stale, A.utcnow())
        self._aviation_changed()
        return True

    async def load_metar(self) -> None:
        av, st = self.aviation, self.aviation.station
        if st is None:
            return
        if await self._fetch_into(av, "metars", lambda: awc.fetch_metars(self.http, st.icao)) and self._runway_auto:
            self._auto_runway()
            self._aviation_changed()

    async def load_taf(self) -> None:
        av, st = self.aviation, self.aviation.station
        if st is not None:
            await self._fetch_into(av, "taf", lambda: awc.fetch_taf(self.http, st.icao))

    async def load_pireps(self) -> None:
        av, st = self.aviation, self.aviation.station
        if st is not None:
            await self._fetch_into(av, "pireps", lambda: awc.fetch_pireps(self.http, st))

    async def load_hazards(self) -> None:
        av, ref = self.aviation, self._aviation_ref()
        if ref is not None and av.choice is not None:
            await self._fetch_into(av, "hazards", lambda: awc.fetch_hazards(self.http, *ref))

    async def load_tfrs(self) -> None:
        av, loc = self.aviation, self.location
        if loc is None or av.choice is None:
            return

        async def fetch():
            tfrs, stale = await faa_tfr.fetch_tfrs(self.http, loc.lat, loc.lon)
            return ([demo_tfr(loc.lat, loc.lon)] if self.demo_alert else []) + tfrs, stale

        await self._fetch_into(av, "tfrs", fetch)

    async def load_notams(self) -> None:
        av, st = self.aviation, self.aviation.station
        if st is not None and faa_notam.configured():
            await self._fetch_into(av, "notams", lambda: faa_notam.fetch_notams(self.http, st.icao))

    async def load_winds(self) -> None:
        av, ref = self.aviation, self._aviation_ref()
        if ref is not None and av.choice is not None:
            await self._fetch_into(av, "winds", lambda: awc.fetch_winds(self.http, *ref))

    def _aviation_changed(self) -> None:
        self._changed("aviation")
        self._drone_changed()

    def set_aviation_station(self, ident: str) -> None:
        ident = ident.strip().upper()
        self.config.aviation_station = "" if ident in ("", "AUTO") else ident
        self._save()
        self._changed("settings")
        self._reset_aviation()
        self._run("av-station", self.resolve_station)

    def runway_ends(self) -> list[tuple[str, int]]:
        st = self.aviation.station
        return [end for r in (st.runways if st else []) for end in r.ends]

    def set_runway(self, label: str | None, heading: int | None) -> None:
        """A published runway end by label, a bare magnetic heading, or neither to go back to automatic."""
        if label and heading is None:
            heading = dict(self.runway_ends()).get(label)
        self._runway_auto = heading is None
        if self._runway_auto:
            self._auto_runway()
        else:
            self.runway = (label or "", heading)
        self._aviation_changed()

    def _auto_runway(self) -> None:
        st = self.aviation.station
        best = A.best_runway(self.runway_ends(), self.aviation.metar, st.magdec if st else None)
        self.runway = best if best is not None else ("", None)

    # ── drone go/no-go ───────────────────────────────────────────────────────
    def _drone_changed(self) -> None:
        loc = self.location
        if loc is None:
            return
        res = self.alerts_result
        if self.demo_alert:
            res = AlertsResult(demo_alerts() + (res.alerts if res else []))
        self.drone = D.evaluate(loc, self.weather, res, self.aviation, self.space, self.config.drone,
                                self.drone_ticks, A.utcnow())
        self._changed("drone")

    def toggle_drone_tick(self, item_id: str) -> None:
        self.drone_ticks ^= {item_id}
        self._drone_changed()

    def clear_drone_ticks(self) -> None:
        self.drone_ticks.clear()
        self._drone_changed()

    def set_drone_plan(self, window_hours: int | None = None, altitude_ft: int | None = None) -> None:
        lim = self.config.drone
        if window_hours is not None:
            lim.window_hours = window_hours
        if altitude_ft is not None:
            lim.altitude_ft = altitude_ft
        lim.clamped()
        self._save()
        self._drone_changed()

    # ── satellites ───────────────────────────────────────────────────────────
    async def load_sats(self, force: bool = False, startup: bool = False) -> None:
        st = self.sats
        now = S.utcnow()
        if force or S.is_due(st.catalog, now, st.refresh_hours, startup=startup):
            self._sat_attempt = now
            st.updating = True
            self._changed("sats")
            try:
                cat = await S.fetch_catalog(self.http, self._sat_all if self._sat_all.satellites else None, force=force)
            except SAT_ERRORS as e:
                st.catalog.stale = bool(st.catalog.satellites)
                st.catalog.error = str(e) or e.__class__.__name__
            else:
                self._set_catalog(cat)
                await asyncio.to_thread(S.save_cache, cat, self.sat_cache)
            finally:
                st.updating = False
        await self.recompute_passes()

    def update_tles(self) -> None:
        self._run("sats", lambda: self.load_sats(force=True))

    def _set_catalog(self, cat: Catalog) -> None:
        self._sat_all = cat
        self.sats.catalog = S.tracked(cat, self.config.sats.track)
        self.sat_missing = S.not_found(cat, self.config.sats.track)

    def _sats_due(self) -> None:
        st, now = self.sats, S.utcnow()
        if st.updating or not S.is_due(st.catalog, now, st.refresh_hours):
            return
        if self._sat_attempt and now - self._sat_attempt < S.RETRY_AFTER:
            return
        self._run("sats", self.load_sats)

    async def recompute_passes(self) -> None:
        st, loc = self.sats, self.location
        if loc is None or not st.catalog.satellites:
            self._changed("sats")
            return
        sats, min_el, now = list(st.catalog.satellites), st.min_el, S.utcnow()
        passes = await asyncio.to_thread(orbit.passes_for, sats, loc.lat, loc.lon, now, 24, min_el)
        if self.location is not loc:
            return
        st.passes, st.computed_at = passes, now
        self._changed("sats")

    @property
    def all_satellites(self) -> Catalog:
        return self._sat_all

    def set_tle_interval(self, hours: float) -> None:
        hours = S.clamp_hours(hours)
        self.config.sats.tle_refresh_hours = self.sats.refresh_hours = hours
        self._save()
        self._changed("sats", "settings")
        self._sats_due()

    def set_sat_min_elevation(self, degrees: float) -> None:
        self.config.sats.min_elevation = degrees
        self.config.sats.clamped()
        self.sats.min_el = self.config.sats.min_elevation
        self._save()
        self._changed("settings")
        self._run("sat-passes", self.recompute_passes)

    def set_sat_track(self, track: list[str]) -> None:
        self.config.sats.track = [t.strip() for t in track if t.strip()]
        self._save()
        self._set_catalog(self._sat_all)
        self.sats.passes = {}
        self._changed("sats", "settings")
        self._run("sat-passes", self.recompute_passes)
