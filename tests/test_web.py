"""`termwx web`: every page renders from recorded data, controls change shared state, CSRF is enforced."""

from __future__ import annotations

import asyncio
import io
import json

import pytest

pytest.importorskip("starlette")
pytest.importorskip("jinja2")

from conftest import FakeHttp
from PIL import Image
from starlette.testclient import TestClient

from termwx import units as U
from termwx.config import Config
from termwx.hub import Hub
from termwx.models import Location
from termwx.web import views as V
from termwx.web.server import create_app, event_stream

CLT = Location("Charlotte", 35.2271, -80.8431, "North Carolina", "United States", "US", "America/New_York")
POST = {"X-Termwx": "1"}


@pytest.fixture
def client(tmp_path):
    cfg = Config(path=tmp_path / "config.toml", location=CLT, desktop_notify=False, bell=False, animate=False)
    hub = Hub(cfg, http=FakeHttp(), sat_cache=tmp_path / "sats.json")

    async def start():
        await hub.start(loops=False)
        await hub.settle()

    app = create_app(hub, start_hub=False)
    with TestClient(app) as c:
        c.portal.call(start)
        c.hub = hub
        c.settle = lambda: c.portal.call(hub.settle)
        yield c


def test_shell(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "Charlotte, NC" in r.text and 'href="#aviation"' in r.text and "/static/app.js" in r.text


@pytest.mark.parametrize("cols", [36, 44, 90])
def test_every_page_renders(client, cols):
    for page in V.PAGES:
        r = client.get(f"/p/{page}?cols={cols}")
        assert r.status_code == 200, page
    assert client.get("/p/nope").status_code == 404


def test_page_content(client):
    now = client.get("/p/now").text
    assert "Next 24 hours" in now and "<svg class=\"hourly\"" in now and "3-day forecast" in now
    assert "KCLT" in now  # aviation summary card
    av = client.get("/p/aviation").text
    assert "KCLT" in av and "METAR" in av and "TAF" in av and "Winds aloft" in av
    assert any(cat in av for cat in ("VFR", "MVFR", "IFR", "LIFR"))
    drone = client.get("/p/drone").text
    assert client.hub.drone.verdict in drone and "Remote pilot certificate" in drone
    sats = client.get("/p/sats").text
    first = client.hub.sats.catalog.satellites[0].short_name
    assert first in sats
    alerts = client.get("/p/alerts").text
    assert client.hub.all_alerts[0].event in alerts
    space = client.get("/p/space").text
    assert "Planetary Kp" in space
    assert "Charlotte" in client.get("/p/settings").text


def test_rich_output_is_escaped(client):
    """Data from the network (alert text, METAR remarks…) can't inject markup."""
    hub = client.hub
    hub.all_alerts[0].description = "<script>alert(1)</script>"
    body = client.get("/p/alerts").text
    assert "<script>alert(1)" not in body and "&lt;script&gt;" in body


def test_scene_frames(client):
    r = client.get("/scene?tick=0&n=4&cols=40")
    data = r.json()
    assert len(data["frames"]) == 4 and data["fps"] > 0 and data["frames"][0]


def test_topbar_fragment(client):
    r = client.get("/f/topbar")
    assert "Charlotte, NC" in r.text and "banner" in r.text  # the fixtures carry active alerts


def test_controls_require_header(client):
    assert client.post("/api/units", json={"units": "metric"}).status_code == 403
    r = client.post("/api/units", json={"units": "metric"}, headers={**POST, "Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403
    assert client.hub.config.units == U.IMPERIAL


def test_units_and_location_controls(client, tmp_path):
    assert client.post("/api/units", json={"units": "metric"}, headers=POST).json()["ok"]
    client.settle()
    assert client.hub.config.units == U.METRIC and client.hub.weather.units == U.METRIC
    assert Config.load(tmp_path / "config.toml").units == U.METRIC

    results = client.get("/api/search?q=Charlotte").json()["results"]
    assert results and results[0]["label"]
    den = {"name": "Denver", "lat": 39.74, "lon": -104.98, "region": "Colorado", "country_code": "US"}
    assert client.post("/api/location", json=den, headers=POST).json()["ok"]
    client.settle()
    assert client.hub.location.name == "Denver"


def test_drone_and_runway_controls(client):
    assert client.post("/api/drone/tick", json={"id": "cert"}, headers=POST).json()["ok"]
    assert "cert" in client.hub.drone_ticks
    assert client.post("/api/drone/plan", json={"altitude_ft": 900}, headers=POST).status_code == 400
    assert client.post("/api/drone/plan", json={"window_hours": 3, "altitude_ft": 250}, headers=POST).json()["ok"]
    assert (client.hub.config.drone.window_hours, client.hub.config.drone.altitude_ft) == (3, 250)
    assert client.post("/api/runway", json={"value": "175"}, headers=POST).json()["ok"]
    assert client.hub.runway == ("", 175)
    assert client.post("/api/runway", json={"value": "banana"}, headers=POST).status_code == 400
    assert client.post("/api/runway", json={"value": ""}, headers=POST).json()["ok"]
    assert client.hub.runway[1] is not None
    assert client.post("/api/nope", json={}, headers=POST).status_code == 404


def test_sat_settings(client):
    norad = client.hub.all_satellites.satellites[0].norad
    r = client.post("/api/sats/settings", json={"min_elevation": 20, "tle_refresh_hours": 6, "track": f"{norad}, NOPE-1"},
                    headers=POST)
    assert r.json()["ok"]
    client.settle()
    assert client.hub.config.sats.min_elevation == 20 and client.hub.config.sats.tle_refresh_hours == 6
    assert [s.norad for s in client.hub.sats.catalog.satellites] == [norad]
    assert "NOPE-1" in client.get("/p/settings").text


def test_radar(client):
    meta = client.get("/radar/meta?w=400&h=500").json()
    assert meta["covered"] and len(meta["frames"]) == 12 and meta["view"]["w"] == 400
    r = client.get(f"/radar/frame.png?w=400&h=500&span={meta['view']['span']}&t={meta['frames'][-1]}")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    assert Image.open(io.BytesIO(r.content)).size == (400, 500)
    zoomed = client.get(f"/radar/meta?w=400&h=500&span={meta['view']['span']}&zoom=1").json()
    assert zoomed["view"]["span"] < meta["view"]["span"]
    panned = client.get("/radar/meta?w=400&h=500&dx=0.25").json()
    assert panned["view"]["lon"] > meta["view"]["lon"]
    assert client.get("/radar/frame.png?t=garbage").status_code == 400


def test_pwa_bits(client):
    m = client.get("/manifest.webmanifest")
    assert json.loads(m.text)["display"] == "standalone"
    assert "termwx-" in client.get("/sw.js").text
    assert client.get("/static/app.css").status_code == 200


async def test_event_stream_reports_changes(tmp_path):
    cfg = Config(path=tmp_path / "config.toml", location=CLT)
    hub = Hub(cfg, http=FakeHttp(), sat_cache=tmp_path / "sats.json", save_config=False)

    class Req:
        async def is_disconnected(self):
            return False

    gen = event_stream(hub, Req())
    hello = await gen.__anext__()
    assert hello.startswith("event: hello")
    nxt = asyncio.ensure_future(gen.__anext__())
    await asyncio.sleep(0)
    hub.toggle_favorite()  # no location yet: nothing happens
    hub.location = CLT
    hub.toggle_drone_tick("cert")
    msg = await asyncio.wait_for(nxt, 2)
    assert json.loads(msg.removeprefix("data: "))["section"] == "drone"
    await gen.aclose()
    assert not hub._listeners
