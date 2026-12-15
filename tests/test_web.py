"""`termwx web`: every page renders from recorded data, controls change shared state, CSRF is enforced."""

from __future__ import annotations

import asyncio
import io
import json
import re

import numpy as np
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
    cfg = Config(path=tmp_path / "config.toml", location=CLT, nearby_mi=0, desktop_notify=False, bell=False, animate=False)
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


def test_asset_version_tracks_static_files(client):
    # the package version alone doesn't change when new code is installed, so a
    # fingerprint of the static files keeps phones from running a cached app.js
    from termwx.web.server import _version

    v = _version()
    assert re.fullmatch(r".+-[0-9a-f]{8}", v)
    assert f"/static/app.js?v={v}" in client.get("/").text
    assert f"termwx-{v}" in client.get("/sw.js").text


async def test_event_stream_reports_changes(tmp_path):
    cfg = Config(path=tmp_path / "config.toml", location=CLT, nearby_mi=0)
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


# ── the interactive radar map ────────────────────────────────────────────────
def _parse_scan(body: bytes) -> tuple[dict, bytes, bytes]:
    import struct

    assert body[:4] == b"TWX1"
    (hl,) = struct.unpack("<I", body[4:8])
    head = json.loads(body[8 : 8 + hl])
    pal = body[8 + hl : 8 + hl + 1024]
    data = body[8 + hl + 1024 :]
    return head, pal, data


def test_radar_map_state_sites_and_outlines(client):
    st = client.get("/radar/state").json()
    assert st["site"]["id"] == "KGSP" and st["site_setting"] == "auto"
    assert st["product"] == "ref" and st["tilt"] == 0 and st["basemap"] == "outlines" and st["mosaic"]
    assert [p["key"] for p in st["products"]][:2] == ["ref", "vel"]
    vel = st["products"][1]
    assert vel["unit"] == "kt" and vel["scale"] == pytest.approx(1.9438, abs=1e-3)
    assert any(c["label"] == "RF" for c in vel["legend"])
    sites = client.get("/radar/sites.json").json()
    assert len(sites) > 150 and {"id", "lat", "lon"} <= set(sites[0])
    r = client.get("/map/states.json")  # the bundled gzip, passed through
    assert r.status_code == 200 and isinstance(r.json(), list) and r.json()[0]["id"]
    assert client.get("/map/nope.json").status_code == 404


def test_radar_map_loop_and_scan(client):
    loop = client.get("/radar/loop").json()
    assert loop["site"]["id"] == "KGSP" and len(loop["frames"]) == 1  # tgftp's newest (the archive fixture is old)
    key = loop["frames"][0]["key"]
    r = client.get(f"/radar/scan/{key}.bin?product=ref")
    assert r.status_code == 200 and r.headers["content-type"] == "application/octet-stream"
    assert "immutable" in r.headers["cache-control"]
    head, pal, data = _parse_scan(r.content)
    assert head["az_bins"] == 720 and head["gates"] == 1840 and head["elevation"] == 0.5
    assert len(data) == 720 * 1840 and len(pal) == 1024
    assert head["values"][2] == -32.0 and head["values"][0] is None
    # the archive object by name, decoded on demand
    r = client.get("/radar/scan/GSP_N0G_2026_12_07_01_34_11.bin")
    head, pal, _ = _parse_scan(r.content)
    assert head["product"] == "vel" and head["rf"] == 1 and pal[4:8] != b"\0\0\0\0"
    assert client.get("/radar/scan/../../etc.bin").status_code == 404
    assert client.get("/radar/scan/GSP_N0B_1999_01_01_00_00_00.bin").status_code in (404, 502)


def test_radar_map_tdwr(client):
    sites = {s["id"]: s for s in client.get("/radar/sites.json").json()}
    assert sites["TCLT"].get("tdwr") is True and "tdwr" not in sites["KGSP"]
    r = client.post("/api/radar", json={"site": "TCLT", "product": "cc", "tilt": 3}, headers=POST)
    st = r.json()["state"]
    assert st["site"] == {**sites["TCLT"]} and st["site_setting"] == "TCLT"
    # no dual-pol at a TDWR: reflectivity instead, the setting kept for the next WSR-88D
    assert st["product"] == "ref" and st["tilt"] == 2 and client.hub.config.radar.product == "cc"
    assert [p["key"] for p in st["products"]] == ["ref", "lref", "vel", "srm"]
    assert st["products"][0]["tilts"] == 3 and st["products"][1]["mosaic"] and not st["products"][2]["mosaic"]
    loop = client.get("/radar/loop?product=lref").json()
    assert loop["site"]["id"] == "TCLT" and loop["frames"]
    head, _, data = _parse_scan(client.get("/radar/scan/CLT_TZ0_2026_12_07_01_34_57.bin").content)
    assert head["product"] == "ref" and head["gates"] == 592 and head["gate_m"] == 150.0 and len(data) == 720 * 592
    assert _parse_scan(client.get("/radar/scan/CLT_TZL_2026_12_07_01_35_34.bin").content)[0]["product"] == "lref"
    r = client.post("/api/radar", json={"site": "KGSP"}, headers=POST)
    assert r.json()["state"]["product"] == "cc"


def test_radar_map_gzip(client):
    r = client.get("/radar/loop")
    key = r.json()["frames"][0]["key"]
    r = client.get(f"/radar/scan/{key}.bin", headers={"Accept-Encoding": "gzip"})
    assert r.headers.get("content-encoding") == "gzip"


def test_radar_map_mosaic_and_overlays(client):
    frames = client.get("/radar/mosaic/frames").json()["frames"]
    assert len(frames) == 12
    r = client.get(f"/radar/mosaic/{frames[-1]}/5/8/12.png")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    full = Image.open(io.BytesIO(r.content)).getchannel("A")
    holed = Image.open(io.BytesIO(client.get(f"/radar/mosaic/{frames[-1]}/5/8/12.png?hole=34.88,-82.22,460").content)).getchannel("A")
    assert np.asarray(holed).sum() < np.asarray(full).sum()  # KGSP's range cut out of the mosaic
    assert client.get(f"/radar/mosaic/{frames[-1]}/12/8/12.png").status_code == 404  # beyond the useful zoom
    assert client.get("/radar/mosaic/nope/5/8/12.png").status_code == 404
    fc = client.get("/radar/overlays?bbox=-84,33,-79,37").json()
    kinds = {f["properties"]["kind"] for f in fc["features"]}
    assert "warning" in kinds
    w = next(f for f in fc["features"] if f["properties"]["kind"] == "warning")
    ring = w["geometry"]["coordinates"][0]
    assert ring[0] == ring[-1] and -90 < ring[0][0] < -70  # lon, lat order
    assert client.get("/radar/overlays").status_code == 400


def test_radar_map_severe_overlays(client):
    fc = client.get("/radar/overlays?bbox=-84,33,-79,37").json()  # the Carolinas
    by = {}
    for f in fc["features"]:
        by.setdefault(f["properties"]["kind"], []).append(f)
    assert {"warning", "watch", "outlook"} <= set(by)
    assert len(by["watch"]) == 5 and by["watch"][0]["properties"]["event"] == "Tornado Watch"  # one per county
    ring = by["watch"][0]["geometry"]["coordinates"][0]
    assert ring[0] == ring[-1] and -82 < ring[0][0] < -80 and 34 < ring[0][1] < 36
    assert {f["properties"]["label"] for f in by["outlook"]} == {"TSTM", "MRGL", "SLGT", "ENH"}  # reaches into GA
    south = client.get("/radar/overlays?bbox=-92,30,-84,36").json()["features"]  # 2021-03-25's high risk
    kinds = {f["properties"]["kind"] for f in south}
    assert {"md", "report"} <= kinds
    tor = next(f for f in south if f["properties"]["kind"] == "report" and f["properties"]["type"] == "T")
    assert tor["geometry"]["type"] == "Point" and tor["properties"]["letter"] == "T" and tor["properties"]["time"]
    assert any(f["properties"].get("label") == "HIGH" for f in south)

    state = client.get("/radar/state").json()
    assert state["layers"] == ["warnings", "watches", "outlook", "mds", "reports", "tfrs"]
    assert set(state["layer_names"]) == set(state["layers"])
    r = client.post("/api/radar", json={"layers": ["warnings", "bogus"]}, headers=POST)
    assert r.json()["state"]["layers"] == ["warnings"]
    assert Config.load(client.hub.config.path).radar.layers == ["warnings"]
    fc = client.get("/radar/overlays?bbox=-84,33,-79,37").json()
    assert {f["properties"]["kind"] for f in fc["features"]} == {"warning"}
    assert client.post("/api/radar", json={"layers": "watches"}, headers=POST).status_code == 400
    assert 'id="rg-overlay-checks"' in client.get("/p/radar").text


def test_radar_map_controls_are_shared(client):
    q = client.hub.subscribe()
    r = client.post("/api/radar", json={"product": "vel", "tilt": 1, "site": "KCAE", "basemap": "streets"}, headers=POST)
    body = r.json()
    assert body["ok"] and body["state"]["product"] == "vel" and body["state"]["site"]["id"] == "KCAE"
    cfg = client.hub.config.radar
    assert (cfg.product, cfg.tilt, cfg.site, cfg.basemap) == ("vel", 1, "KCAE", "streets")
    assert Config.load(client.hub.config.path).radar.site == "KCAE"  # saved
    assert ("radar", client.hub.revs["radar"]) == q.get_nowait()
    client.hub.unsubscribe(q)
    assert client.post("/api/radar", json={"site": "ZZZZ"}, headers=POST).status_code == 400
    assert client.post("/api/radar", json={"product": "zzz"}, headers=POST).status_code == 400
    assert client.post("/api/radar", json={"site": "auto"}).status_code == 403  # no X-Termwx header
    assert client.post("/api/radar", json={"site": "auto"}, headers=POST).json()["state"]["site"]["id"] == "KGSP"


def test_radar_page_has_map_and_fallback(client):
    html = client.get("/p/radar").text
    assert 'id="rg-map"' in html and 'id="radar-png"' in html
    for path in ("/static/radar.js", "/static/vendor/maplibre-gl.mjs", "/static/vendor/maplibre-gl-worker.mjs"):
        r = client.get(path)
        assert r.status_code == 200 and "javascript" in r.headers["content-type"], path


def test_radar_map_more_products(client):
    st = client.get("/radar/state").json()
    assert [p["key"] for p in st["products"]] == ["ref", "vel", "srm", "cc", "zdr", "kdp"]
    cc = next(p for p in st["products"] if p["key"] == "cc")
    assert cc["unit"] == "" and cc["decimals"] == 2 and cc["legend"][0]["label"] == "0.2" and cc["tilts"] == 4
    for product, key in (("srm", "GSP_N0G_2026_12_07_01_34_11"), ("cc", "GSP_N0C_2026_12_07_01_34_11"),
                         ("zdr", "GSP_N0X_2026_12_07_01_34_11"), ("kdp", "GSP_N0K_2026_12_07_01_34_11")):
        r = client.get(f"/radar/scan/{key}.bin?product={product}")
        assert r.status_code == 200, product
        head, _, data = _parse_scan(r.content)
        assert head["product"] == product and head["gates"] == 1200 and len(data) == 720 * 1200
    vel = _parse_scan(client.get("/radar/scan/GSP_N0G_2026_12_07_01_34_11.bin?product=vel").content)[2]
    srm = _parse_scan(client.get("/radar/scan/GSP_N0G_2026_12_07_01_34_11.bin?product=srm").content)[2]
    assert vel != srm  # storm motion taken out
    assert client.get("/radar/scan/GSP_N0B_2026_12_07_01_34_11.bin?product=cc").status_code == 404  # wrong product
    loop = client.post("/api/radar", json={"product": "kdp", "tilt": 3}, headers=POST).json()["state"]
    assert loop["product"] == "kdp" and loop["tilt"] == 3


def test_radar_map_storm_markers(client):
    st = client.get("/radar/state").json()
    assert st["markers"] is True
    r = client.get("/radar/markers").json()
    assert r["site"] == "KGSP" and list(r["frames"]) == ["2026-12-07T01:34:11Z"]  # the loop's frame
    m = r["frames"]["2026-12-07T01:34:11Z"]
    assert len(m["cells"]) == 60 and len(m["mesos"]) == 5 and len(m["tvs"]) == 2
    h3 = next(c for c in m["cells"] if c["id"] == "H3")
    assert len(h3["fcst"]) == 5 and h3["fcst"][0] == [h3["lon"], h3["lat"]]  # GeoJSON order
    assert all(h["color"].startswith("#") for h in m["hail"]) and len(m["hail"]) < 26  # only hail worth drawing
    assert next(x for x in m["mesos"] if x["id"] == "271")["rank"] == 8
    body = client.post("/api/radar", json={"markers": False}, headers=POST).json()
    assert body["state"]["markers"] is False and client.hub.config.radar.markers is False
    html = client.get("/p/radar").text
    assert 'id="rg-l-markers"' in html


def test_radar_map_placefiles(client):
    url = "https://example.org/feeds/test.txt"
    state = client.get("/radar/state").json()
    assert state["placefiles"] == [] and state["max_placefiles"] == 16
    assert client.get("/radar/placefiles?bbox=-84,33,-79,37").json()["features"] == []
    r = client.post("/api/radar", json={"placefiles": [{"url": url}, {"url": "https://example.org/feeds/l3attr.txt", "enabled": False}]},
                    headers=POST)
    assert [p["enabled"] for p in r.json()["state"]["placefiles"]] == [True, False]
    assert client.hub.config.radar.placefiles[0].url == url
    fc = client.get("/radar/placefiles?bbox=-84,33,-79,37").json()
    assert fc["status"] == [{"url": url, "title": "Test Spotters & Shapes", "error": "", "stale": False}]
    by = {}
    for f in fc["features"]:
        by.setdefault(f["properties"]["g"], []).append(f["properties"])
    assert len(by["poly"]) == 2 and len(by["line"]) == 1 and len(by["icon"]) == 3 and len(by["text"]) == 4
    square = next(p for p in by["poly"] if p["op"] < 1)
    assert square["color"] == "rgb(0,128,255)" and square["op"] == pytest.approx(96 / 255, abs=1e-3)
    pat = next(p for p in by["icon"] if p["hover"].startswith("Pat"))
    assert pat["img"] == "pfi:0-1:1" and pat["off"] == [0, 0] and pat["th"] == 999
    label = next(p for p in by["text"] if p["img"].endswith(":Pat Example"))
    assert label["img"] == "pft:rgb(255,255,255):13:Pat Example" and label["off"] == [15, -10]  # +y up → screen −y
    sheet_url = fc["sheets"]["0-1"]["url"]
    png = client.get(sheet_url)
    assert png.status_code == 200 and png.headers["content-type"] == "image/png"
    assert Image.open(io.BytesIO(png.content)).mode == "RGBA"
    assert client.get("/radar/placefile-sheet?u=https://example.org/other.png").status_code == 404
    assert client.get("/radar/placefiles?bbox=0,0,1,1").json()["features"] == []
    assert client.get("/radar/placefiles").status_code == 400
    state = client.get("/radar/state").json()
    assert state["placefiles"][0]["title"] == "Test Spotters & Shapes" and state["placefiles"][0]["items"] == 10
    assert client.post("/api/radar", json={"placefiles": [{"url": "file:///etc/passwd"}]}, headers=POST).status_code == 400
    assert client.post("/api/radar", json={"placefiles": "x"}, headers=POST).status_code == 400
    assert client.post("/api/radar", json={"placefiles": []}, headers=POST).json()["state"]["placefiles"] == []
    html = client.get("/p/radar").text
    assert 'id="rg-pf-list"' in html and 'id="rg-pf-add"' in html
