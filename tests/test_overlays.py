"""Radar map overlays: watches by county, the SPC outlook and discussions, storm reports."""

from __future__ import annotations

import json

import pytest
from conftest import FIXTURES, FakeHttp
from PIL import Image

from termwx import overlays as O
from termwx import radar as R
from termwx import render_radar as RR
from termwx.api import nws
from termwx.api.http import FetchError
from termwx.api.overlays import OverlayFeed
from termwx.config import Config

CLT = (35.2271, -80.8431)
BHM = (33.52, -86.80)  # Birmingham: in the 2021-03-25 high risk


def _load(name):
    return json.loads((FIXTURES / name).read_text())


def test_county_fips_line_up_with_county_outlines():
    assert len(R.load_county_fips()) == len(R.load_counties())
    meck = R.county_rings([37119])
    assert len(meck) == 1
    w, s, e, n = meck[0][:4]
    assert w / 1000 < CLT[1] < e / 1000 and s / 1000 < CLT[0] < n / 1000
    assert R.county_rings([99999]) == []


def test_outlook_mds_reports():
    outlook = O.parse_outlook(_load("spc_day1otlk_cat.json"))
    assert [o.label for o in outlook] == ["TSTM", "MRGL", "SLGT", "ENH", "MDT", "HIGH"]
    assert outlook[-1].name == "high" and outlook[-1].color == "#CC00CC"
    mds = O.parse_mds(_load("iem_spc_mcd.json"))
    assert [m.number for m in mds] == [255, 256, 257, 258] and mds[0].concerning == "TORNADO WATCH 50"
    reports = O.parse_reports(_load("iem_lsr.json"))
    assert {r.kind for r in reports} <= set(O.REPORT_KINDS) and not any(r.kind == "S" for r in reports)  # no snow
    hail = next(r for r in reports if r.kind == "H" and r.magnitude == "1.25")
    assert hail.text == "hail 1.25 in, 1 SW Zion Hill, MS" and hail.letter == "H"
    assert sum(r.kind == "T" for r in reports) == 17


def test_contains_and_describe():
    outlook = O.parse_outlook(_load("spc_day1otlk_cat.json"))
    high = outlook[-1]
    assert O.contains(high.polygons, *BHM) and not O.contains(high.polygons, *CLT)
    ov = O.Overlays(outlook, O.parse_mds(_load("iem_spc_mcd.json")), O.parse_reports(_load("iem_lsr.json")))
    assert "SPC high risk" in O.describe(BHM, ov)
    assert O.describe(CLT, ov) == ["SPC general thunder"]
    tor = next(r for r in ov.reports if r.kind == "T")
    assert any(s.startswith("tornado") and s.endswith("Z") for s in O.describe((tor.lat, tor.lon), ov))
    md = ov.mds[0]
    inside = (sum(p[0] for p in md.polygons[0]) / len(md.polygons[0]), sum(p[1] for p in md.polygons[0]) / len(md.polygons[0]))
    assert f"MD {md.number}: tornado watch 50" in O.describe(inside, ov)
    narrow = ov.in_view((-81.5, 34.8, -80.2, 35.6))  # around Charlotte
    assert [o.label for o in narrow.outlook] == ["TSTM", "MRGL", "SLGT"] and narrow.mds == [] and narrow.reports == []


async def test_watches_by_county():
    warnings, _ = await nws.fetch_area_warnings(FakeHttp(), ["NC", "SC"])
    watch = next(w for w in warnings if R.is_watch(w))
    assert O.describe(CLT, None, warnings) == ["Tornado Watch"]
    assert O.describe((35.9, -79.0), None, warnings) == []  # Durham: not in the watch
    view = R.View(*CLT, 150, 300, 300)
    base = Image.new("RGBA", (300, 300), R.BG)
    with_watch = R.compose(base, None, view, [watch])
    x, y = view.to_px(*CLT)
    assert with_watch.getpixel((round(x), round(y)))[:3] != R.BG[:3]  # shaded yellow
    far = view.to_px(36.0, -81.6)
    assert with_watch.getpixel((round(far[0]), round(far[1])))[:3] == R.BG[:3]


def test_terminal_drawing_and_text():
    ov = O.Overlays(O.parse_outlook(_load("spc_day1otlk_cat.json")), O.parse_mds(_load("iem_spc_mcd.json")),
                    O.parse_reports(_load("iem_lsr.json")))
    view = R.View(*BHM, 300, 400, 400)
    base = Image.new("RGBA", (400, 400), R.BG)
    plain = R.compose(base, None, view)
    drawn = R.compose(base, None, view, overlays=ov, font_px=12)
    assert plain.tobytes() != drawn.tobytes()
    glyphs = RR.report_glyphs(ov, view)
    assert "T" in {g[2] for g in glyphs}
    legend = RR.legend([], 0, False, overlays=ov.in_view(view.bounds())).plain
    assert "SPC high" in legend and "MD " in legend and "T tornado" in legend


async def test_overlay_feed_caches_and_keeps_last_good():
    http = FakeHttp()
    feed = OverlayFeed()
    ov = await feed.get(http, ["outlook", "mds", "reports"])
    assert ov.outlook and ov.mds and ov.reports
    n = len(http.calls)
    await feed.get(http, ["outlook", "mds", "reports"])
    assert len(http.calls) == n  # within the TTL
    only = await feed.get(http, ["outlook"])
    assert only.outlook and not only.mds and not only.reports
    feed._at.clear()
    down = FakeHttp({"spc.noaa.gov": FetchError("down"), "mesonet": FetchError("down")})
    again = await feed.get(down, ["outlook", "mds", "reports"])
    assert again.outlook and feed.errors["outlook"] == "down"  # last good copy
    assert (await OverlayFeed().get(down, ["outlook"])).outlook == []


def test_config_layers_round_trip(tmp_path):
    cfg = Config(path=tmp_path / "c.toml")
    assert cfg.radar.layers == list(O.DEFAULT_LAYERS)
    cfg.radar.layers = ["watches", "reports"]
    cfg.save()
    assert Config.load(tmp_path / "c.toml").radar.layers == ["watches", "reports"]
    (tmp_path / "d.toml").write_text('[radar]\nlayers = ["reports", "bogus", "warnings"]\n')
    assert Config.load(tmp_path / "d.toml").radar.layers == ["warnings", "reports"]


@pytest.mark.parametrize("bad", [None, {}, {"features": [{"properties": {"type": "T"}}]}])
def test_parsers_tolerate_junk(bad):
    assert O.parse_outlook(bad) == [] and O.parse_mds(bad) == [] and O.parse_reports(bad) == []
