"""The radar's storm markers: tracks, hail, mesocyclones and TVS, decoded and loaded per frame."""

from __future__ import annotations

import math
from datetime import timedelta

import pytest
from conftest import FIXTURES, KGSP, TVS_IJ, VOLUME, FakeHttp, hail_product, tvs_product
from PIL import Image, ImageDraw

from termwx import radar as R
from termwx import render_radar as RR
from termwx.api import level3 as A
from termwx.api.http import FetchError
from termwx.nexrad import level3 as L3
from termwx.nexrad import sites as S
from termwx.nexrad import storms as ST


def _fixture(name: str) -> bytes:
    return (FIXTURES / "l3" / name).read_bytes()


def _azran(lat, lon):
    """Azimuth (°) and range (nm) from KGSP."""
    site = S.get("KGSP")
    km = site.distance_km(lat, lon)
    p1, p2, dl = math.radians(site.lat), math.radians(lat), math.radians(lon - site.lon)
    az = math.degrees(math.atan2(math.sin(dl) * math.cos(p2),
                                 math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl))) % 360
    return az, km / ST.KM_PER_NM


@pytest.fixture(scope="module")
def nst() -> ST.Markers:
    return ST.decode(_fixture("GSP_NST_2026_12_07_01_34_11"))


def test_storm_tracks(nst):
    assert nst.time == VOLUME and len(nst.cells) == 60 and not (nst.hail or nst.mesos or nst.tvs)
    d1 = next(c for c in nst.cells if c.id == "D1")
    az, nm = _azran(d1.lat, d1.lon)
    assert az == pytest.approx(234, abs=1) and nm == pytest.approx(47, abs=1)  # the table's AZRAN
    assert (d1.from_deg, d1.speed_kt) == (260, 36)
    h3 = next(c for c in nst.cells if c.id == "H3")
    assert len(h3.forecast) == 5 and h3.forecast[0] == (h3.lat, h3.lon)  # now, +15 … +60 min
    assert _azran(*h3.forecast[-1]) == pytest.approx((37, 23), abs=1.5)  # the table's 60 MIN position
    assert h3.past and h3.past[-1] == (h3.lat, h3.lon)  # oldest first, ending here
    # Cells past the text pages get their movement from the forecast; it agrees where both exist.
    assert sum(c.speed_kt is not None for c in nst.cells) == 41


def test_hail_from_packets_and_pages():
    hail = ST.decode(hail_product()).hail
    l4 = next(h for h in hail if h.id == "L4")
    assert (l4.posh, l4.poh, l4.size_in) == (30, 90, 1.0)
    assert _azran(l4.lat, l4.lon) == pytest.approx((11, 109), abs=1)
    assert all(h.id for h in hail)  # every packet matched to its page column
    assert R.hail_color(l4) == R.HAIL and R.hail_color(ST.Hail("x", 0, 0, 0, 10, 0.5)) is None


def test_mesocyclones():
    mesos = ST.decode(_fixture("GSP_NMD_2026_12_07_01_34_11")).mesos
    assert len(mesos) == 5
    m = next(x for x in mesos if x.id == "271")
    assert (m.rank, m.storm, m.low_rv_kt, m.tvs) == (8, "S3", 20, False) and m.radius_km == 3.5
    assert _azran(m.lat, m.lon) == pytest.approx((35, 96), abs=1)
    assert any(x.track and x.forecast for x in mesos)


def test_tvs_and_empty_products():
    tvs = ST.decode(tvs_product()).tvs
    assert [t.elevated for t in tvs] == [False, True]
    i, j = TVS_IJ[0]
    assert _azran(tvs[0].lat, tvs[0].lon) == pytest.approx(
        (math.degrees(math.atan2(i, j)), math.hypot(i, j) / 4 / ST.KM_PER_NM), abs=0.5)
    empty = ST.decode(_fixture("JAX_141md_no_data"))  # tgftp's header-only "nothing detected"
    assert not empty and empty.time is not None
    with pytest.raises(L3.DecodeError):
        ST.decode(_fixture("GSP_N0B_2026_12_07_01_34_11"))  # not a storm product
    with pytest.raises(L3.DecodeError):
        ST.decode(b"junk" * 50)


def test_nearest(nst):
    d1 = next(c for c in nst.cells if c.id == "D1")
    assert nst.nearest(d1.lat, d1.lon)[0] == "cell D1 from 260° at 36 kt"
    assert nst.nearest(KGSP[0] + 3, KGSP[1]) == []


async def test_load_markers_per_frame_with_newest_hail_and_tvs():
    http, cache = FakeHttp(), A.ScanCache()
    earlier = VOLUME - timedelta(minutes=7, seconds=38)
    got = await A.load_markers(http, S.get("KGSP"), [earlier, VOLUME], cache)
    assert list(got) == [VOLUME]  # nothing archived for the earlier volume (no fixture)
    later = VOLUME + timedelta(minutes=6)  # a newer scan whose storm products haven't landed yet
    carried = await A.load_markers(FakeHttp(), S.get("KGSP"), [VOLUME, later, later + timedelta(minutes=6)], A.ScanCache())
    assert carried[later] is carried[VOLUME] and later + timedelta(minutes=6) not in carried
    m = got[VOLUME]
    assert len(m.cells) == 60 and len(m.mesos) == 5 and len(m.hail) == 26 and len(m.tvs) == 2
    urls = [u for u, _ in http.calls]
    assert any(u.endswith("GSP_NST_2026_12_07_01_34_11") for u in urls)
    assert any("DS.p59hi/SI.kgsp" in u for u in urls) and any("DS.61tvs/SI.kgsp" in u for u in urls)
    assert not any("DS.58sti" in u for u in urls)  # the archive had the newest tracks
    n = len(http.calls)
    again = await A.load_markers(http, S.get("KGSP"), [earlier, VOLUME], cache)
    assert len(again[VOLUME].cells) == 60
    assert not any("GSP_NST_2026_12_07_01_34_11" in u or "tgftp" in u for u, _ in http.calls[n:])  # cached


async def test_load_markers_falls_back_to_tgftp_for_the_newest_volume():
    http = FakeHttp({"GSP_NST_": FetchError("missing", 404), "GSP_NMD_": FetchError("missing", 404)})
    got = await A.load_markers(http, S.get("KGSP"), [VOLUME], A.ScanCache())
    assert len(got[VOLUME].cells) == 60 and len(got[VOLUME].mesos) == 5
    assert any("DS.58sti/SI.kgsp" in u for u, _ in http.calls)
    # tgftp's newest is a volume the archive already has (a newer scan is out): not counted twice
    later = VOLUME + timedelta(minutes=6)
    got = await A.load_markers(FakeHttp(), S.get("KGSP"), [VOLUME, later], A.ScanCache())
    assert len(got[VOLUME].cells) == 60 and len(got[VOLUME].mesos) == 5 and got[later] is got[VOLUME]
    http = FakeHttp({"amazonaws": FetchError("down"), "tgftp": FetchError("down")})
    assert await A.load_markers(http, S.get("KGSP"), [VOLUME], A.ScanCache()) == {}


async def test_markers_drawn_in_both_terminal_modes():
    http = FakeHttp()
    m = (await A.load_markers(http, S.get("KGSP"), [VOLUME], A.ScanCache()))[VOLUME]
    view = R.View(*KGSP, 150, 400, 400)
    blank = Image.new("RGBA", (400, 400), R.BG)
    drawn = blank.copy()
    R.draw_markers(ImageDraw.Draw(drawn), view, m, font_px=12)
    assert drawn.tobytes() != blank.tobytes()
    tvs = view.to_px(m.tvs[0].lat, m.tvs[0].lon)
    assert drawn.getpixel((round(tvs[0]), round(tvs[1]) - 2))[:3] == R.TVS[:3]
    glyphs = RR.marker_glyphs(m, view)
    assert {g[2] for g in glyphs} >= {"▼", "▽", "◉", "D1"}
    assert "TVS" in RR.legend([], 0, False, markers=m).plain
