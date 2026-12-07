from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from PIL import Image
from rich.console import Console

from conftest import FIXTURES, FakeHttp, FetchError, load
from termwx import radar as R, render_radar as RR
from termwx.api import nws, radar as AR
from termwx.screens_radar import RadarScreen

CLT = (35.2271, -80.8431)
TILE_PNG = FIXTURES / "iem_n0q_5_7_12.png"
N0Q = {tuple(R.N0Q_PALETTE[i * 3 : i * 3 + 3]): i / 2 - 32 for i in range(256)}


def view(span=150, w=160, h=90, lat=CLT[0], lon=CLT[1]) -> R.View:
    return R.View(lat, lon, span, w, h)


# ── geometry ─────────────────────────────────────────────────────────────────
def test_mercator_round_trip():
    for lat, lon in [CLT, (0.0, 0.0), (47.6, -122.3), (25.8, -80.2)]:
        x, y = R.world_xy(lat, lon)
        lat2, lon2 = R.world_latlon(x, y)
        assert lat2 == pytest.approx(lat, abs=1e-9) and lon2 == pytest.approx(lon, abs=1e-9)


def test_view_center_and_span():
    v = view(150, 160, 90)
    assert v.to_px(*CLT) == pytest.approx((80, 45))
    w, s, e, n = v.bounds()
    # 150 mi across at Charlotte's latitude is about 2.65° of longitude
    assert e - w == pytest.approx(150 / (69.17 * 0.8172), rel=0.01)
    assert s < CLT[0] < n


def test_tile_zoom_and_keys():
    hb = view(150, 160, 90)  # half-block: ~1 px per mile → z7
    assert R.tile_zoom(hb) == 7
    keys = R.tile_keys(hb, 7)
    # Charlotte sits in tile x=35, y=50 at z7
    assert (35, 50) in keys and len(keys) <= 4
    big = view(600, 1400, 800)
    z = R.tile_zoom(big)
    assert R.MIN_Z <= z <= R.MAX_Z and len(R.tile_keys(big, z)) <= R.MAX_TILES
    assert R.tile_zoom(view(40, 1400, 800)) == R.MAX_Z


def test_zoom_span_steps_and_clamps():
    assert R.zoom_span(150, 1) == 75
    assert R.zoom_span(150, -1) == 300
    assert R.zoom_span(600, -1) == 600
    assert R.zoom_span(40, 1) == 40
    assert R.zoom_span(170, 1) == 75  # an odd saved span snaps to the nearest step first


def test_pan_moves_by_a_quarter_view():
    v = view(150, 160, 90)
    east = v.panned(0.25, 0)
    assert east.lon > v.lon and east.lat == pytest.approx(v.lat)
    assert v.to_px(east.lat, east.lon)[0] == pytest.approx(120)
    north = v.panned(0, -0.25)
    assert north.lat > v.lat and v.to_px(north.lat, north.lon)[1] == pytest.approx(45 - 22.5)


def test_frame_times():
    latest = datetime(2026, 11, 29, 2, 40, tzinfo=timezone.utc)
    times = R.frame_times(latest)
    assert len(times) == R.FRAMES and times[-1] == latest
    assert all(b - a == timedelta(minutes=5) for a, b in zip(times, times[1:]))


def test_coverage():
    assert R.in_coverage(*CLT)
    assert not R.in_coverage(61.2, -149.9)  # Anchorage
    assert not R.in_coverage(21.3, -157.9)  # Honolulu


# ── basemap data ─────────────────────────────────────────────────────────────
def test_map_data_loads_and_culls():
    states = R.load_states()
    assert {"NC", "SC", "CA", "TX"} <= {s["id"] for s in states}
    assert len(R.load_counties()) > 3000
    v = view(150)
    assert set(R.states_in_view(v)) >= {"NC", "SC"}
    assert "CA" not in R.states_in_view(v)
    near = R.cull(R.load_counties(), v)
    assert 20 < len(near) < 400


def test_pick_places_avoids_collisions_and_home():
    v = view(300, 140, 84)
    places = R.pick_places(v, 20)
    names = [p.name for p in places]
    assert "Charlotte" not in names  # under the home marker
    assert "Greensboro" in names
    boxes = [(p.x - 1, p.y // 2, p.x + len(p.name) + 2) for p in places]
    for i, a in enumerate(boxes):
        for b in boxes[i + 1 :]:
            assert not (a[1] == b[1] and a[0] < b[2] and b[0] < a[2]), (a, b)


# ── tiles and compositing ────────────────────────────────────────────────────
def test_clean_tile_drops_weak_echoes():
    raw = Image.open(TILE_PNG).convert("RGBA")
    clean = R.clean_tile(raw)
    kept = dropped = 0
    for a, b in zip(raw.get_flattened_data(), clean.get_flattened_data()):
        if not a[3]:
            assert not b[3]
            continue
        dbz = N0Q[a[:3]]
        if b[3]:
            kept += 1
            assert dbz >= R.MIN_DBZ - 1  # Pillow's palette lookup can land half a step off
        else:
            dropped += 1
            assert dbz < R.MIN_DBZ + 1
    assert kept > 10000 and dropped > 500


def test_dbz_legend_colors():
    assert R.dbz_color(40) == "#ead204"
    assert R.dbz_color(50) == "#ff0000"


def test_radar_layer_stitches_tiles():
    v = view(600, 200, 120, lat=39.0, lon=-95.0)
    z = R.tile_zoom(v)
    keys = R.tile_keys(v, z)
    tile = R.clean_tile(Image.open(TILE_PNG))
    layer = R.radar_layer({k: tile for k in keys}, v, z)
    assert layer.size == (200, 120)
    assert any(px[3] for px in layer.get_flattened_data())
    empty = R.radar_layer({k: None for k in keys}, v, z)
    assert not any(px[3] for px in empty.get_flattened_data())


class _W:
    def __init__(self, event, polygons):
        self.event, self.polygons = event, polygons


def test_compose_draws_radar_warnings_and_home():
    v = view(150, 160, 90)
    base = R.basemap(v)
    radar = Image.new("RGBA", (v.width, v.height), (0, 0, 0, 0))
    radar.putpixel((10, 10), (255, 0, 0, 255))
    svr = _W("Severe Thunderstorm Warning", [[(35.1, -81.1), (35.1, -80.7), (35.4, -80.7), (35.4, -81.1)]])
    img = R.compose(base, radar, v, [svr], home=CLT)
    assert img.size == (160, 90)
    assert img.getpixel((10, 10))[:3] == (255, 0, 0)
    x, y = v.to_px(35.1, -80.9)  # bottom edge of the polygon
    assert img.getpixel((round(x), round(y)))[:3] == R.WARNING_COLORS["Severe Thunderstorm Warning"]
    assert img.getpixel((80, 45))[:3] == R.MARKER[:3]
    assert base.getpixel((10, 10)) != img.getpixel((10, 10))  # the cached base map is untouched


def test_touches_view():
    v = view(150)
    assert R.touches_view([[(35.1, -81.1), (35.4, -80.7), (35.1, -80.7)]], v)
    assert not R.touches_view([[(30.0, -90.0), (30.5, -89.5), (30.0, -89.5)]], v)
    assert not R.touches_view([], v)


def test_warning_draw_order():
    assert R.warning_rank("Tornado Warning") == 0
    assert R.warning_rank("Severe Thunderstorm Warning") == 1
    assert R.warning_rank("Something Else Warning") == len(R.WARNING_COLORS)


async def test_fetch_tiles_uses_the_cache():
    http = FakeHttp()
    cache = AR.TileCache()
    when = datetime(2026, 11, 29, 2, 40, tzinfo=timezone.utc)
    keys = [(35, 50), (36, 50)]
    tiles, failures = await AR.fetch_tiles(http, when, 7, keys, cache)
    assert failures == 0 and all(tiles[k] is not None for k in keys)
    assert http.calls[0][0].endswith("ridge::USCOMP-N0Q-202611290240/7/35/50.png")
    n = len(http.calls)
    await AR.fetch_tiles(http, when, 7, keys, cache)
    assert len(http.calls) == n


async def test_fetch_tiles_failures_are_not_cached():
    http = FakeHttp({"tile.py": FetchError("HTTP 503", 503)})
    cache = AR.TileCache()
    when = datetime(2026, 11, 29, 2, 40, tzinfo=timezone.utc)
    tiles, failures = await AR.fetch_tiles(http, when, 7, [(35, 50)], cache)
    assert failures == 1 and tiles[(35, 50)] is None and len(cache) == 0


def test_tile_cache_evicts_oldest():
    cache = AR.TileCache(maxsize=2)
    img = Image.new("RGBA", (1, 1))
    cache.put("a", img)
    cache.put("b", img)
    cache.get("a")
    cache.put("c", img)
    assert "a" in cache and "c" in cache and "b" not in cache


async def test_fetch_latest():
    latest, stale = await AR.fetch_latest(FakeHttp())
    assert latest == datetime(2026, 11, 29, 2, 40, tzinfo=timezone.utc) and not stale


# ── NWS polygons ─────────────────────────────────────────────────────────────
def test_parse_alerts_keeps_polygons():
    alerts = nws.parse_alerts(load("nws_area_alerts.json"))
    svr = next(a for a in alerts if a.event == "Severe Thunderstorm Warning")
    assert svr.polygons and svr.polygons[0][0] == (35.10, -81.10)  # (lat, lon)
    assert next(a for a in alerts if a.event == "Flood Watch").polygons == []


async def test_fetch_area_warnings_only_polygons():
    http = FakeHttp()
    warnings, _ = await nws.fetch_area_warnings(http, ["SC", "NC"])
    assert [w.event for w in warnings] == ["Severe Thunderstorm Warning"]
    assert http.calls[-1][1]["area"] == "NC,SC"
    assert await nws.fetch_area_warnings(http, []) == ([], False)


# ── half-block rendering ─────────────────────────────────────────────────────
def render_text(renderable, width) -> list[list]:
    console = Console(width=width, color_system="truecolor", file=open("/dev/null", "w"))
    return console.render_lines(renderable, console.options.update(width=width), pad=False)


def test_halfblock_colors_and_overlays():
    img = Image.new("RGB", (3, 4))
    img.putpixel((0, 0), (255, 0, 0))
    img.putpixel((0, 1), (0, 0, 255))
    lines = render_text(RR.HalfBlock(img, {(1, 2): ("X", RR.Style(color="#ffffff"))}), 3)
    assert len(lines) == 2
    first = lines[0][0]
    assert first.text.startswith("▀")
    assert first.style.color.triplet == (255, 0, 0) and first.style.bgcolor.triplet == (0, 0, 255)
    second = "".join(seg.text for seg in lines[1])
    assert second == "▀▀X"


def test_overlays_place_labels_and_home():
    places = [R.Place("Hickory", 5, 9, 1)]
    over = RR.overlays(places, (20, 10), cols=30, rows=10)
    assert over[(4, 5)][0] == "•" and "".join(over[(4, 6 + i)][0] for i in range(7)) == "Hickory"
    assert over[(5, 20)][0] == "✚"


def test_header_and_legend_text():
    frame = datetime(2026, 11, 29, 2, 40, tzinfo=timezone.utc)
    hdr = RR.header("Charlotte, NC", frame, 11, 12, frame + timedelta(minutes=7), 150, "imperial",
                    True, False, False, "", "America/New_York").plain
    assert "9:40p" in hdr and "7 min ago" in hdr and "frame 12/12" in hdr and "150 mi" in hdr
    assert "241 km" in RR.header("x", None, 0, 0, frame, 150, "metric", False, False, False, "", "").plain
    leg = RR.legend([_W("Severe Thunderstorm Warning", [[]])], 1, False).plain
    assert "Severe Thunderstorm" in leg and "TFR" in leg and "Iowa Environmental Mesonet" in leg


# ── the screen ───────────────────────────────────────────────────────────────
async def wait_for_frames(pilot, scr, n=R.FRAMES):
    for _ in range(100):
        await pilot.pause(0.05)
        if len(scr.frames) >= n and not scr.fetching:
            return
    raise AssertionError(f"only {len(scr.frames)} frames")


async def test_radar_screen_opens_zooms_and_closes(tmp_path):
    from test_app import make_app, settle, shown

    app = make_app(tmp_path)
    async with app.run_test(size=(120, 40)) as pilot:
        await settle(pilot, app)
        await pilot.press("m")
        scr = app.screen
        assert isinstance(scr, RadarScreen) and not scr.graphics
        await wait_for_frames(pilot, scr)
        await app.workers.wait_for_complete()
        assert [w.event for w in scr.warnings] == ["Severe Thunderstorm Warning"]
        assert "frame 12/12" in shown(scr.query_one("#radar-header"))
        assert "Severe Thunderstorm" in shown(scr.query_one("#radar-foot"))
        tiles = len(app.radar_tiles)
        assert tiles > 0
        await pilot.press("comma")
        assert scr.index == R.FRAMES - 2 and not scr.playing
        await pilot.press("plus")
        assert scr._span == 75 and app.config.radar.span_mi == 75
        await wait_for_frames(pilot, scr)
        await pilot.press("right")
        assert scr.view.lon > CLT[1]
        await pilot.press("c")
        assert scr.view.lon == pytest.approx(CLT[1])
        await pilot.press("escape")
        assert not isinstance(app.screen, RadarScreen)
        await pilot.press("m")
        await wait_for_frames(pilot, app.screen)


async def test_radar_screen_outside_coverage(tmp_path):
    from test_app import make_app, settle, shown
    from termwx.models import Location

    app = make_app(tmp_path)
    async with app.run_test(size=(120, 40)) as pilot:
        await settle(pilot, app)
        app.location = Location("Anchorage", 61.2, -149.9, "Alaska", "United States", "US", "America/Anchorage")
        await pilot.press("m")
        await pilot.pause(0.2)
        scr = app.screen
        assert "No radar here" in shown(scr.query_one("#radar-map"))
        assert not any("tile.py" in url for url, _ in app.http.calls)


async def test_radar_screen_offline(tmp_path):
    from test_app import make_app, settle, shown

    app = make_app(tmp_path, http=FakeHttp({"n0q_0.json": FetchError("network down")}))
    async with app.run_test(size=(120, 40)) as pilot:
        await settle(pilot, app)
        await pilot.press("m")
        await pilot.pause(0.2)
        await app.workers.wait_for_complete()
        assert "radar unavailable" in shown(app.screen.query_one("#radar-header"))


def test_config_round_trip(tmp_path):
    from termwx.config import Config

    cfg = Config(path=tmp_path / "c.toml")
    cfg.radar.span_mi, cfg.radar.counties, cfg.radar.graphics = 75.0, False, "off"
    cfg.save()
    back = Config.load(tmp_path / "c.toml").radar
    assert (back.span_mi, back.counties, back.graphics) == (75.0, False, "off")
    (tmp_path / "bad.toml").write_text('[radar]\ngraphics = "nope"\nspan_mi = -5\n')
    bad = Config.load(tmp_path / "bad.toml").radar
    assert bad.graphics == "auto" and bad.span_mi == 10.0

