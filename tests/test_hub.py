"""The headless Hub behind `termwx web`: same data and controls as the TUI, no Textual."""

from __future__ import annotations

import pytest
from conftest import FakeHttp, FetchError

from termwx import drone as D
from termwx import units as U
from termwx.config import Config
from termwx.hub import Hub
from termwx.models import Location

CLT = Location("Charlotte", 35.2271, -80.8431, "North Carolina", "United States", "US", "America/New_York")
DEN = Location("Denver", 39.74, -104.98, "Colorado", country_code="US")


def make_hub(tmp_path, http=None, **kw) -> Hub:
    cfg = Config(path=tmp_path / "config.toml", location=CLT, nearby_mi=0, desktop_notify=False, bell=False, animate=False)
    kw.setdefault("sat_cache", tmp_path / "sats.json")
    return Hub(cfg, http=http or FakeHttp(), **kw)


@pytest.fixture
async def hub(tmp_path):
    h = make_hub(tmp_path)
    await h.start(loops=False)
    await h.settle()
    yield h
    await h.stop()


async def test_loads_every_section(hub):
    assert hub.location == CLT
    assert hub.weather and hub.weather.current.temp is not None
    assert hub.space and hub.space.kp
    assert hub.alerts_result and len(hub.alerts_result.alerts) == 7
    assert hub.all_alerts and hub.panel_alerts is hub.alerts_result
    assert hub.aviation.station.icao == "KCLT" and hub.aviation.metar and hub.aviation.taf.data
    assert hub.runway[0]  # auto-picked from the METAR wind
    assert hub.discussion is not None
    assert hub.drone is not None and hub.drone.verdict in (D.GO, D.CAUTION, D.NOGO, D.UNKNOWN, D.NOT_READY)
    assert hub.sats.catalog.satellites and hub.sats.passes


async def test_subscribers_hear_changes(hub):
    q = hub.subscribe()
    hub.toggle_drone_tick("cert")
    seen = []
    while not q.empty():
        seen.append(q.get_nowait()[0])
    assert "drone" in seen
    hub.unsubscribe(q)


async def test_location_change_resets_aviation_and_ticks(tmp_path):
    http = FakeHttp()
    hub = make_hub(tmp_path, http=http)
    await hub.start(loops=False)
    await hub.settle()
    hub.toggle_drone_tick("cert")
    before = sum("stationinfo" in u for u, _ in http.calls)
    hub.set_location(DEN)
    await hub.settle()
    assert not hub.drone_ticks
    assert sum("stationinfo" in u for u, _ in http.calls) > before
    assert hub.aviation.station is None and "no METAR station" in hub.aviation.choice.error
    assert Config.load(tmp_path / "config.toml").location.name == "Denver"
    await hub.stop()


async def test_units_change_refetches_and_saves(tmp_path):
    http = FakeHttp()
    hub = make_hub(tmp_path, http=http)
    await hub.start(loops=False)
    await hub.settle()
    n = sum("api.open-meteo.com/v1/forecast" in u for u, _ in http.calls)
    hub.set_units(U.METRIC)
    await hub.settle()
    assert sum("api.open-meteo.com/v1/forecast" in u for u, _ in http.calls) == n + 1
    assert Config.load(tmp_path / "config.toml").units == U.METRIC
    await hub.stop()


async def test_aviation_partial_failure_keeps_everything_else(tmp_path):
    http = FakeHttp({"api/data/metar": FetchError("HTTP 502", 502), "api/data/pirep": FetchError("timeout")})
    hub = make_hub(tmp_path, http=http)
    await hub.start(loops=False)
    await hub.settle()
    av = hub.aviation
    assert av.station.icao == "KCLT" and av.metar is None and av.metars.error == "HTTP 502"
    assert av.pireps.error == "timeout" and av.taf.data is not None
    assert hub.weather and hub.space and hub.alerts_result
    await hub.stop()


async def test_controls_persist(tmp_path):
    hub = make_hub(tmp_path)
    await hub.start(loops=False)
    await hub.settle()
    assert hub.toggle_favorite() is True
    hub.set_drone_plan(window_hours=4, altitude_ft=200)
    hub.set_sat_min_elevation(25)
    hub.set_tle_interval(12)
    hub.set_aviation_station("kclt")
    await hub.settle()
    cfg = Config.load(tmp_path / "config.toml")
    assert [f.name for f in cfg.favorites] == ["Charlotte"]
    assert (cfg.drone.window_hours, cfg.drone.altitude_ft) == (4, 200)
    assert cfg.sats.min_elevation == 25 and cfg.sats.tle_refresh_hours == 12
    assert cfg.aviation_station == "KCLT" and hub.aviation.choice.source == "explicit"
    await hub.stop()


async def test_runway_manual_and_auto(hub):
    ends = hub.runway_ends()
    assert ends
    label, heading = ends[-1]
    hub.set_runway(label, None)
    assert hub.runway == (label, heading)
    hub.set_runway(None, 123)
    assert hub.runway == ("", 123)
    hub.set_runway(None, None)
    assert hub.runway[0] in dict(ends)


async def test_sat_track_narrows_catalog(hub):
    first = hub.all_satellites.satellites[0]
    hub.set_sat_track([str(first.norad)])
    await hub.settle()
    assert [s.norad for s in hub.sats.catalog.satellites] == [first.norad]
    hub.set_sat_track(["NOT-A-SAT"])
    assert hub.sat_missing == ["NOT-A-SAT"]


async def test_demo_alert(tmp_path):
    hub = make_hub(tmp_path, demo_alert=True)
    await hub.start(loops=False)
    await hub.settle()
    assert any("Severe Thunderstorm" in a.event for a in hub.all_alerts)
    assert hub.aviation.tfrs.data[0].raw.startswith("[DEMO")
    assert hub.drone.verdict == D.NOGO
    await hub.stop()
