"""GRLevelX placefiles: parsing, fetching on their own Refresh, drawing in the terminal."""

from __future__ import annotations

import time

import pytest
from conftest import FIXTURES, FakeHttp, FetchError
from PIL import Image

from termwx import placefile as PF
from termwx import radar as R
from termwx import render_radar as RR
from termwx.api.placefiles import PlacefileFeed
from termwx.config import (
    MAX_PLACEFILES,
    Config,
    PlacefileSetting,
    parse_placefiles,
    placefile_url_ok,
)

PFX = FIXTURES / "placefiles"
TEST_URL = "https://example.org/feeds/test.txt"
CLT = (35.2271, -80.8431)


def synthetic() -> PF.Placefile:
    return PF.parse((PFX / "synthetic.txt").read_text(), TEST_URL)


def sheet() -> Image.Image:
    return PF.sheet_rgba(Image.open(PFX / "storm_attribute.png"))


# ── parsing ──────────────────────────────────────────────────────────────────
def test_parse_synthetic():
    pf = synthetic()
    assert pf.title == "Test Spotters & Shapes" and pf.refresh_s == 120
    assert pf.icon_files[1] == PF.IconFile(1, 32, 32, 16, 16, "https://example.org/feeds/storm_attribute.png")
    assert pf.skipped == 4  # the Line inside an Object, TimeRange, a junk line, latitude 91
    pat, sam, off_sheet = pf.icons
    assert pat.hover == "Pat Example\n2026-12-07 21:30 UTC\nSTATIONARY"  # two quoted strings, \n undone
    assert (pat.lat, pat.lon, pat.dx, pat.dy) == (35.30, -80.75, 0, 0)
    assert sam.angle == 45 and sam.index == 10 and off_sheet.index == 99
    texts = {t.text: t for t in pf.texts}
    assert (texts["Pat Example"].dx, texts["Pat Example"].dy, texts["Pat Example"].size) == (15, 10, 13)
    assert texts["Sam P."].threshold == 60  # set inside its Object …
    assert texts["Uptown"].threshold == 20 and texts["Uptown"].color == (0, 255, 255, 255)  # … which ended there
    assert texts["BIG LABEL"].size == 18
    square, tri = pf.polygons
    assert square.color == (0, 128, 255, 96) and square.threshold == 999  # the first vertex's color
    assert len(tri.points) == 3 and tri.color == (255, 200, 0, 255)  # 5 vertices: one triangle
    (track,) = pf.lines
    assert track.width == 3 and track.color == (0, 255, 255, 255) and track.hover == "Test track A"


def test_parse_iem_placefiles():
    tml = PF.parse((PFX / "iem_time_mot_loc.txt").read_text())
    assert tml.refresh_s == 86400 and len(tml.lines) == 12 and len(tml.texts) == 150 and tml.skipped == 0
    assert tml.lines[0].color == (255, 255, 0, 255) and tml.lines[0].hover == "NWS Warning Track (CAE-SV-3)\n263/49"
    assert {t.threshold for t in tml.texts} == {10.0} and tml.texts[0].text == "2147z"
    l3 = PF.parse((PFX / "iem_l3attr.txt").read_text(), "https://mesonet.agron.iastate.edu/request/grx/l3attr.txt")
    assert l3.refresh_s == 180 and l3.icons and l3.lines and l3.skipped == 0
    assert l3.icons[0].hover.startswith("KACG [T0] 03:09 Z\nDrct: 180")
    assert {ln.threshold for ln in l3.lines} == {45.0}  # the Object's Threshold: 999 didn't leak
    asos = PF.parse((PFX / "iem_asos.txt").read_text())
    temp, dew = asos.texts[:2]
    assert (temp.dy, dew.dy, temp.threshold) == (13, -13, 150)  # +y is up: temperature above dew point
    assert asos.icons[0].angle == 230 and asos.icons[0].threshold == 999


@pytest.mark.parametrize("junk", ["", "Line: 2\n1, 2\n", "Icon: a,b,c\nEnd:\nEnd:\n", "Object: 1\nText: 1,2\n", "\x00" * 50,
                                  'Text: 35, -80, 1, "unterminated', "Color: x y z\nPolygon:\n1,1\n2,2\nEnd:",
                                  "IconFile: 1, 0, 0, 0, 0, \"x.png\""])
def test_parse_never_raises(junk):
    PF.parse(junk)


def test_threshold_and_hover():
    pf = synthetic()
    big = next(t for t in pf.texts if t.text == "BIG LABEL")  # Threshold 20 nm
    assert PF.view_range_nm(40) == pytest.approx(17.4, abs=0.1)
    assert PF.visible(big, 40) and not PF.visible(big, 150)
    assert PF.hover_near([pf], 35.30, -80.75, 150, 3) == ["Pat Example · 2026-12-07 21:30 UTC · STATIONARY"]
    assert len(PF.hover_near([pf], 35.30, -80.75, 150, 5)) == 2  # the track ends 4.5 km away
    assert PF.hover_near([pf], 35.25, -81.00, 150, 5) == ["Test track A"]  # near a line vertex
    assert PF.hover_near([pf], 33.0, -84.0, 150, 5) == []


def test_icon_sheets():
    s = sheet()
    assert s.mode == "RGBA" and s.getpixel((0, 0))[3] == 0  # black → transparent
    f = PF.IconFile(1, 32, 32, 16, 16, "")
    cell = PF.icon_cell(s, f, 6)  # second row: the TVS ring
    assert cell.size == (32, 32) and cell.getchannel("A").getextrema()[1] == 255
    assert PF.icon_cell(s, f, 17) is None and PF.icon_cell(s, f, 0) is None  # 4×4 cells
    r, g, _ = PF.icon_color(PF.icon_cell(s, f, 1))
    assert g > r  # the green storm-cell icon


# ── fetching ─────────────────────────────────────────────────────────────────
async def test_feed_refresh_and_errors():
    http = FakeHttp()
    feed = PlacefileFeed()
    (got,) = await feed.get(http, [TEST_URL])
    assert got.title == "Test Spotters & Shapes" and not got.error and set(got.sheets) == {1}
    assert feed.sheet_png("https://example.org/feeds/storm_attribute.png").startswith(b"\x89PNG")
    assert feed.sheet_png("https://evil.example/x.png") is None  # only sheets a placefile asked for
    n = len(http.calls)
    await feed.get(http, [TEST_URL])
    assert len(http.calls) == n  # within its Refresh: 2 (minutes)
    got.at = time.monotonic() - 121
    down = FakeHttp({"example.org": FetchError("HTTP 503")})
    (again,) = await feed.get(down, [TEST_URL])
    assert again.error == "HTTP 503" and again.stale and again.placefile is got.placefile and again.sheets
    (missing,) = await feed.get(FakeHttp(), ["https://example.org/feeds/nope.txt"])
    assert missing.placefile is None and missing.error and missing.title == "example.org/feeds/nope.txt"
    assert feed.loaded(TEST_URL) is None  # dropped once it's no longer asked for
    (asos,) = await PlacefileFeed().get(FakeHttp(), ["https://example.org/feeds/asos.txt"])
    assert asos.placefile and set(asos.sheets) == {1}  # windbarbs.png yes; cloudcover.png isn't there


def test_config_placefiles(tmp_path):
    assert placefile_url_ok("https://x.org/a.php?b=1") and not placefile_url_ok("ftp://x.org/a")
    assert not placefile_url_ok("https://") and not placefile_url_ok("https://x.org/a b") and not placefile_url_ok(None)
    items = [{"url": "https://a.org/1"}, {"url": "https://a.org/1"}, {"url": "javascript:alert(1)"}, "junk",
             {"url": "https://a.org/2", "enabled": False}]
    assert parse_placefiles(items) == [PlacefileSetting("https://a.org/1"), PlacefileSetting("https://a.org/2", False)]
    assert len(parse_placefiles([{"url": f"https://a.org/{i}"} for i in range(40)])) == MAX_PLACEFILES
    cfg = Config(path=tmp_path / "c.toml")
    cfg.radar.placefiles = [PlacefileSetting(TEST_URL), PlacefileSetting('https://b.org/x?q="y"', False)]
    cfg.save()
    assert Config.load(tmp_path / "c.toml").radar.placefiles == cfg.radar.placefiles


# ── drawing ──────────────────────────────────────────────────────────────────
def test_terminal_drawing():
    pf = synthetic()
    layers = [(pf, {1: sheet()})]
    view = R.View(*CLT, 40, 600, 600)  # close enough for the Threshold 20 items
    base = Image.new("RGBA", (600, 600), R.BG)
    plain = R.compose(base, None, view)
    drawn = R.compose(base, None, view, font_px=14, placefiles=layers)
    x, y = (round(v) for v in view.to_px(35.30, -80.75))
    assert plain.getpixel((x, y)) != drawn.getpixel((x, y))  # Pat's icon
    sx, sy = (round(v) for v in view.to_px(35.33, -81.0))
    r, _, b, _ = drawn.getpixel((sx, sy))
    assert b > r  # inside the translucent blue square
    wide = R.compose(base, None, R.View(*CLT, 300, 600, 600), font_px=14, placefiles=layers)
    assert wide.tobytes() != plain.tobytes()
    blocks = R.compose(base, None, view, placefiles=layers)  # half-blocks: shapes but no icons
    assert blocks.getpixel((x, y)) == plain.getpixel((x, y))
    glyphs = RR.placefile_glyphs(layers, view)
    assert len(glyphs) == 3 and {g[2] for g in glyphs} == {"•"}
    assert len(RR.placefile_glyphs(layers, R.View(*CLT, 300, 600, 600))) == 2  # the Threshold 20 icon drops out


def test_legend_lists_placefiles():
    class L:
        title, error, placefile = "Test Spotters & Shapes", "", object()

    class Bad:
        title, error, placefile = "example.org/feeds/nope.txt", "HTTP 404", None

    text = RR.legend([], 0, False, placefiles=[L(), Bad()]).plain
    assert "◆ Test Spotters & Shapes" in text and "nope.txt ⚠" in text


async def test_radar_screen_adds_a_placefile(tmp_path):
    from test_app import make_app, settle, shown
    from test_radar import NO_SITE, wait_for_frames

    app = make_app(tmp_path, http=FakeHttp(dict(NO_SITE)))
    async with app.run_test(size=(120, 40)) as pilot:
        await settle(pilot, app)
        await pilot.press("m")
        scr = app.screen
        await wait_for_frames(pilot, scr)
        await pilot.press("o", "end", "enter")  # "+ add a placefile URL…" is the last option
        await pilot.press(*TEST_URL, "enter")
        await app.workers.wait_for_complete()
        await pilot.pause(0.1)
        assert app.config.radar.placefiles == [PlacefileSetting(TEST_URL)]
        assert Config.load(app.config.path).radar.placefiles == [PlacefileSetting(TEST_URL)]
        assert "◆ Test Spotters" in shown(scr.query_one("#radar-foot"))
        await pilot.press("i")  # the cursor starts at home (Charlotte)
        scr.cursor = (35.30, -80.75)
        scr.draw()
        assert "Pat Example · 2026-12-07 21:30 UTC" in shown(scr.query_one("#radar-foot"))
        await pilot.press("i")
        await pilot.press("o", "end", "up", "up", "enter")  # toggle it off: … placefile, + add…, − remove…
        await app.workers.wait_for_complete()
        assert app.config.radar.placefiles[0].enabled is False
        assert "◆ Test Spotters" not in shown(scr.query_one("#radar-foot"))
        await pilot.press("o", "end", "enter", "enter")  # remove… → the only one
        assert app.config.radar.placefiles == []
        await pilot.press("o", "end", "enter", *"ftp://nope", "enter")
        assert app.config.radar.placefiles == []
