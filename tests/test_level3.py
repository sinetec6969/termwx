"""Single-site NEXRAD: sites, Level 3 decoding, resampling, and fetching the loop.

Fixtures are KGSP's 0.5° super-res reflectivity (N0B) and velocity (N0G) from
the 01:34 UTC volume on 2026-12-07, with a squall line across the Carolinas, and
the Charlotte TDWR's (TCLT) view of the same line a minute later.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from itertools import pairwise

import numpy as np
import pytest
from conftest import FIXTURES, FakeHttp

from termwx import radar as R
from termwx.api import level3 as A
from termwx.api.http import FetchError
from termwx.nexrad import level3 as L
from termwx.nexrad import products as P
from termwx.nexrad import resample as RS
from termwx.nexrad import sites as S

N0B = FIXTURES / "l3" / "GSP_N0B_2026_12_07_01_34_11"
N0G = FIXTURES / "l3" / "GSP_N0G_2026_12_07_01_34_11"
VOLUME = datetime(2026, 12, 7, 1, 34, 11, tzinfo=UTC)
CLT = (35.2271, -80.8431)
TZ0 = FIXTURES / "l3" / "CLT_TZ0_2026_12_07_01_34_57"
TV0 = FIXTURES / "l3" / "CLT_TV0_2026_12_07_01_34_57"
TZL = FIXTURES / "l3" / "CLT_TZL_2026_12_07_01_35_34"
TDWR_SCAN = datetime(2026, 12, 7, 1, 34, 57, tzinfo=UTC)


@pytest.fixture(scope="module")
def ref() -> L.Scan:
    return L.decode(N0B.read_bytes())


@pytest.fixture(scope="module")
def vel() -> L.Scan:
    return L.decode(N0G.read_bytes())


# ── sites ────────────────────────────────────────────────────────────────────
def test_sites_nearest_and_lookup():
    assert S.nearest(*CLT).id == "KGSP"  # "auto": the nearest WSR-88D, not the airport's TDWR
    assert [s.id for s, _ in S.by_distance(*CLT, tdwr=False)[:2]] == ["KGSP", "KCAE"]
    assert S.by_distance(*CLT)[0][0].id == "TCLT"
    assert S.get("gsp").id == "KGSP" and S.get("KCAE").name == "Columbia"
    assert S.get("nope") is None
    assert S.resolve("auto", *CLT).id == "KGSP"
    assert S.resolve("KRAX", *CLT).id == "KRAX"
    assert S.resolve("XXXX", *CLT).id == "KGSP"  # unknown → nearest
    assert len(S.all_sites()) > 150


# ── decoding ─────────────────────────────────────────────────────────────────
def test_decode_reflectivity_header_and_geometry(ref):
    assert ref.code == 153 and ref.vcp == 212
    assert ref.time == VOLUME and ref.elevation == 0.5
    assert (ref.lat, ref.lon) == (34.883, -82.22)
    assert ref.data.shape == (720, 1840) and ref.gate_m == 250.0 and ref.first_gate_m == 0.0
    assert ref.range_m == 460_000
    assert abs(float(ref.widths.mean()) - 0.5) < 0.01 and ref.widths.min() >= 0.3  # 0.4–0.6° jitter around 0.5°
    assert ref.rf_level is None


def test_decode_reflectivity_values_match_header_maximum(ref):
    assert ref.values[2] == -32.0 and ref.values[3] == -31.5
    assert math.isnan(ref.values[0]) and math.isnan(ref.values[1])
    seen = ref.values[ref.data]
    assert np.nanmax(seen) == 58.0  # the product description block's own maximum (halfword 47)


def test_decode_velocity(vel):
    assert vel.code == 154 and vel.data.shape == (720, 1200) and vel.range_m == 300_000
    assert vel.rf_level == 1 and vel.values[2] == -63.5
    seen = vel.values[vel.data]
    lo, hi = np.nanmin(seen), np.nanmax(seen)
    # Header halfwords 47/48 give the extremes in knots: -117 and 122.
    assert round(lo / 0.514444) == -117 and round(hi / 0.514444) == 122


def test_decode_without_wmo_header(ref):
    raw = N0B.read_bytes()
    bare = L.decode(raw[raw.index(b"\x00\x99"):])
    assert bare.time == ref.time and np.array_equal(bare.data, ref.data)


@pytest.mark.parametrize("raw", [b"", b"garbage" * 40, N0B.read_bytes()[:2000]])
def test_decode_rejects_bad_input(raw):
    with pytest.raises(L.DecodeError):
        L.decode(raw)


def test_lut_and_value_at(ref):
    assert (ref.lut >= 0).all()  # 720 half-degree radials cover every 0.1°
    r, g = np.argwhere(ref.data > 100)[0]
    az = float(ref.azimuths[r]) + 0.25
    assert ref.value_at(az, (g + 0.5) * 250) == float(ref.values[ref.data[r, g]])
    assert ref.value_at(az, 500_000) is None  # past the last gate


def test_value_at_reports_range_folding(vel):
    r, g = np.argwhere(vel.data == 1)[0]
    assert vel.value_at(float(vel.azimuths[r]) + 0.25, (g + 0.5) * 250) == "RF"


# ── products / palettes ──────────────────────────────────────────────────────
def test_palettes(ref, vel):
    pal = ref.palette(P.get("ref"))
    assert pal.shape == (256, 4) and pal[0, 3] == 0 and pal[1, 3] == 0
    weak = (5 + 32) * 2 + 2  # 5 dBZ: under MIN_DBZ, hidden
    strong = (50 + 32) * 2 + 2
    assert pal[weak, 3] == 0 and pal[strong, 3] == 255
    vp = vel.palette(P.get("vel"))
    assert tuple(vp[1][:3]) == P.RF_COLOR and vp[1, 3] == 255
    assert vel.palette(P.get("vel")) is vp  # cached per product
    assert P.display(P.get("vel"), 10.0) == (pytest.approx(19.438, abs=1e-3), "kt")
    assert P.display(P.get("vel"), 10.0, "metric") == (10.0, "m/s")
    assert P.get("nonsense").key == "ref"
    assert P.for_code(94).key == "ref" and P.for_code(154).key == "vel" and P.for_code(1) is None


# ── resampling ───────────────────────────────────────────────────────────────
def test_resample_matches_polar_lookup(ref):
    view = R.View(ref.lat, ref.lon, 150, 300, 240)
    lv = RS.levels(ref, view)
    assert lv.shape == (240, 300)
    cx, cy = view.center
    checked = 0
    for py, px in np.argwhere(lv > 0)[::997][:40]:
        lat, lon = R.world_latlon(cx + (px + 0.5 - 150) / view.scale, cy + (py + 0.5 - 120) / view.scale)
        expect = ref.level_at(*_polar(ref, lat, lon))
        assert expect is not None and abs(int(expect) - int(lv[py, px])) <= 40  # same gate, or its neighbour at a boundary
        checked += 1
    assert checked >= 20


def _polar(scan, lat, lon):
    from termwx.aviation import bearing_deg
    from termwx.hf import haversine_km

    rng = haversine_km(scan.lat, scan.lon, lat, lon) * 1000 / math.cos(math.radians(scan.elevation))
    return bearing_deg(scan.lat, scan.lon, lat, lon), rng


def test_resample_outside_range_is_transparent(ref):
    far = R.View(ref.lat + 8, ref.lon, 75, 50, 50)  # ~900 km north
    assert not RS.levels(ref, far).any()
    img = RS.render(ref, far, P.get("ref"))
    assert img.mode == "RGBA" and img.getextrema()[3] == (0, 0)


def test_render_and_sample(ref, vel):
    view = R.View(ref.lat, ref.lon, 300, 200, 200)
    img = RS.render(ref, view, P.get("ref"))
    assert img.size == (200, 200) and img.getextrema()[3][1] == 255
    assert RS.sample(ref, *CLT) == 20.5
    assert RS.sample(vel, *CLT) == 30.5  # moving away from Greer, toward the northeast
    assert RS.sample(ref, 45.0, -82.0) is None


# ── fetching ─────────────────────────────────────────────────────────────────
def test_parse_listing_and_keys():
    keys, token = A.parse_listing((FIXTURES / "l3" / "listing_page.xml").read_text())
    assert len(keys) == 3 and all(k.startswith("GSP_N0B_2026_12_07_01") for k in keys)
    assert token
    assert A.key_time("GSP_N0B_2026_12_07_01_34_11") == VOLUME
    assert A.key_time("junk") is None
    assert A.key_for(S.get("KGSP"), "N0G", VOLUME) == "GSP_N0G_2026_12_07_01_34_11"


async def test_load_loop_from_archive_and_cache():
    http, cache = FakeHttp(), A.ScanCache()
    now = VOLUME + timedelta(minutes=5)
    frames, failed = await A.load_loop(http, S.get("KGSP"), P.get("ref"), 0, cache, now=now)
    assert failed == 0 and [k for k, _ in frames] == ["GSP_N0B_2026_12_07_01_34_11"]
    assert frames[0][1].code == 153
    listing = [p for u, p in http.calls if u.endswith(".amazonaws.com/")]
    assert listing and listing[0]["prefix"] == "GSP_N0B_2026_12_07"
    assert listing[0]["start-after"] == "GSP_N0B_2026_12_07_00_39_11"
    downloads = sum(1 for u, _ in http.calls if "GSP_N0B_" in u and not u.endswith("/"))
    await A.load_loop(http, S.get("KGSP"), P.get("ref"), 0, cache, now=now)
    assert sum(1 for u, _ in http.calls if "GSP_N0B_" in u and not u.endswith("/")) == downloads  # cached


async def test_load_loop_velocity_tilt_and_too_old():
    http, cache = FakeHttp(), A.ScanCache()
    frames, _ = await A.load_loop(http, S.get("KGSP"), P.get("vel"), 0, cache, now=VOLUME + timedelta(minutes=2))
    assert [s.code for _, s in frames] == [154]
    # Two hours later the hour-long loop no longer reaches the fixture; tgftp gives the newest scan instead.
    frames, _ = await A.load_loop(http, S.get("KGSP"), P.get("ref"), 0, cache, now=VOLUME + timedelta(hours=2))
    assert len(frames) == 1 and any("tgftp" in u and "DS.p94r0/SI.kgsp" in u for u, _ in http.calls)


async def test_load_loop_falls_back_to_tgftp_then_gives_up():
    http = FakeHttp({"amazonaws.com/": FetchError("down")})
    frames, failed = await A.load_loop(http, S.get("KGSP"), P.get("ref"), 0, A.ScanCache(), now=VOLUME)
    assert len(frames) == 1 and failed == 0
    http = FakeHttp({"amazonaws.com/": FetchError("down"), "tgftp": FetchError("down")})
    assert await A.load_loop(http, S.get("KGSP"), P.get("ref"), 0, A.ScanCache(), now=VOLUME) == ([], 1)


def test_scan_cache_is_lru():
    c = A.ScanCache(maxsize=2)
    a, b, d = object(), object(), object()
    c.put("a", a)
    c.put("b", b)
    assert c.get("a") is a
    c.put("d", d)
    assert "b" not in c and "a" in c and len(c) == 2


# ── more products: dual-pol and storm-relative velocity ─────────────────────
def _decode(pid: str) -> L.Scan:
    return L.decode((FIXTURES / "l3" / f"GSP_{pid}_2026_12_07_01_34_11").read_bytes())


@pytest.mark.parametrize(("pid", "code", "lo", "hi"), [
    ("N0C", 161, 0.2, 1.06),  # correlation coefficient
    ("N0X", 159, -8.0, 8.0),  # ZDR, dB
    ("N0K", 163, -2.1, 10.0),  # KDP, °/km
])
def test_decode_dual_pol(pid, code, lo, hi):
    s = _decode(pid)
    assert s.code == code and s.gate_m == 250 and s.gates == 1200 and s.elevation == 0.5
    used = s.values[np.unique(s.data)]
    used = used[~np.isnan(used)]
    assert used.size > 50 and lo <= used.min() and used.max() <= hi
    p = L.product_for(s)
    assert p is not None and p.key in ("cc", "zdr", "kdp") and p.code == code
    assert s.palette(p)[np.unique(s.data)].any()


def test_decode_srm_product_56_in_metres_per_second_with_motion():
    s = _decode("N0S")
    assert s.code == 56 and s.gate_m == 1000 and s.rf_level == 15
    assert s.values[1] == pytest.approx(-64 * P.KT_TO_MS) and s.values[14] == pytest.approx(64 * P.KT_TO_MS)
    speed, direction = s.motion
    assert speed / P.KT_TO_MS == pytest.approx(46.3) and direction == pytest.approx(240.8)


def test_storm_relative_matches_the_nws_product(vel):
    s56 = _decode("N0S")
    srm = L.storm_relative(vel, s56.motion)
    assert srm.motion == s56.motion and srm.data.shape == vel.data.shape
    # untouched: no-data and range-folded gates, and the value table
    assert ((vel.data <= 1) == (srm.data <= 1)).all() and (srm.data[vel.data == 1] == 1).all()
    assert np.array_equal(srm.values, vel.values, equal_nan=True)
    # NWS's own (4-bit, 1 km) SRM: the derived super-res one lands in the same band almost everywhere,
    # where ground-relative velocity mostly doesn't
    bands = s56.values[1:15]
    agree = raw = total = 0
    for r in range(0, 360, 3):
        az = float(s56.azimuths[r] + s56.widths[r] / 2)
        for g in range(5, 120, 3):
            lv = int(s56.data[r, g])
            if np.isnan(s56.values[lv]):
                continue
            a, b = srm.value_at(az, (g + 0.5) * 1000), vel.value_at(az, (g + 0.5) * 1000)
            if not isinstance(a, float) or not isinstance(b, float):
                continue
            total += 1
            agree += abs(int(np.searchsorted(bands, a, side="right")) - lv) <= 1
            raw += abs(int(np.searchsorted(bands, b, side="right")) - lv) <= 1
    assert total > 1000 and agree / total > 0.9 and raw / total < 0.5


async def test_load_loop_srm_derives_from_velocity():
    http, cache = FakeHttp(), A.ScanCache()
    frames, failed = await A.load_loop(http, S.get("KGSP"), P.get("srm"), 0, cache, now=VOLUME + timedelta(minutes=2))
    assert failed == 0 and [k for k, _ in frames] == ["GSP_N0G_2026_12_07_01_34_11"]  # the velocity scan's key
    scan = frames[0][1]
    assert scan.motion is not None and scan is cache.get("GSP_N0G_2026_12_07_01_34_11~srm")
    assert any("GSP_N0S_2026_12_07_01_34_11" in u for u, _ in http.calls)  # motion from the same volume
    assert not np.array_equal(scan.data, cache.get("GSP_N0G_2026_12_07_01_34_11").data)


async def test_storm_motion_falls_back_to_tgftp_then_fails():
    http, cache = FakeHttp({"GSP_N0S_": FetchError("missing", 404)}), A.ScanCache()
    motion = await A.storm_motion(http, S.get("KGSP"), VOLUME, cache)
    assert motion[1] == pytest.approx(240.8) and any("DS.56rm0/SI.kgsp" in u for u, _ in http.calls)
    calls = len(http.calls)
    assert await A.storm_motion(http, S.get("KGSP"), VOLUME, cache) == motion  # tgftp's answer is remembered
    assert not any("tgftp" in u for u, _ in http.calls[calls:])
    http = FakeHttp({"GSP_N0S_": FetchError("missing", 404), "DS.56rm0": FetchError("down")})
    with pytest.raises(A.NoMotion):
        await A.storm_motion(http, S.get("KGSP"), VOLUME, A.ScanCache())
    frames, failed = await A.load_loop(http, S.get("KGSP"), P.get("srm"), 0, A.ScanCache(), now=VOLUME + timedelta(minutes=2))
    assert frames == [] and failed == 1


def test_value_formatting():
    assert P.fmt(P.get("ref"), 42.5) == "42.5 dBZ"
    assert P.fmt(P.get("vel"), -10.0) == "-19.4 kt" and P.fmt(P.get("vel"), -10.0, "metric") == "-10.0 m/s"
    assert P.fmt(P.get("cc"), 0.973) == "0.97" and P.fmt(P.get("kdp"), 1.5) == "1.50 °/km"
    assert P.label(P.get("srm"), 10) == "+19" and P.label(P.get("srm"), 0) == "0" and P.label(P.get("cc"), 0.95) == "0.95"
    assert [p.tilts_for(S.get("KGSP")) for p in P.for_site(S.get("KGSP"))] == [4, 2, 2, 4, 4, 4]
    assert [p.tilts_for(S.get("TCLT")) for p in P.for_site(S.get("TCLT"))] == [3, 1, 3, 3]


# ── TDWR ─────────────────────────────────────────────────────────────────────
def test_tdwr_sites():
    t = S.get("TCLT")
    assert t.tdwr and t.network == "TDWR" and t.l3_id == "CLT" and t.label == "TCLT Charlotte, NC (TDWR)"
    assert S.get("clt") is t and not S.get("KGSP").tdwr and S.get("KGSP").network == "NEXRAD"
    assert S.resolve("TCLT", *CLT) is t and S.resolve("auto", *CLT).id == "KGSP"
    assert sum(s.tdwr for s in S.all_sites()) >= 45
    assert S.get("TORD").name == "Chicago O'Hare" and S.get("KJGX").name == "Robins AFB"


def test_tdwr_products():
    t, k = S.get("TCLT"), S.get("KGSP")
    assert [p.key for p in P.for_site(t)] == ["ref", "lref", "vel", "srm"]  # no dual-pol
    assert [p.key for p in P.for_site(k)] == ["ref", "vel", "srm", "cc", "zdr", "kdp"]
    assert P.get("ref").ids_for(t) == ("TZ0", "TZ1", "TZ2") and P.get("ref").tilts_for(k) == 4
    assert P.get("srm").ids_for(t) == ("TV0", "TV1", "TV2")
    assert P.get("lref").tgftp_for(t) == ("186zl",) and not P.get("lref").available(k)
    assert P.pick("cc", t).key == "ref" and P.pick("cc", k).key == "cc" and P.pick("vel", t).key == "vel"
    assert P.get("ref").reflectivity and P.get("lref").reflectivity and not P.get("vel").reflectivity


def test_decode_tdwr_reflectivity_matches_kgsp(ref):
    tz = L.decode(TZ0.read_bytes())
    assert (tz.code, tz.radials, tz.gates, tz.gate_m, tz.elevation, tz.time) == (180, 360, 592, 150.0, 0.2, TDWR_SCAN)
    assert (tz.lat, tz.lon) == (35.337, -80.885) and round(tz.range_m / 1000) == 89
    assert tz.rf_level is None and np.nanmax(tz.values[tz.data]) == 51.5
    assert L.product_for(tz).key == "ref"
    # the same squall line from both radars: in the same place (5 km off agrees less) and close in strength
    pts = [(lat, lon) for lat in np.arange(34.8, 35.9, 0.02) for lon in np.arange(-81.5, -80.2, 0.024)]

    def agree(dlat: float) -> float:
        pairs = [(a, b) for lat, lon in pts if isinstance(a := RS.sample(tz, lat, lon), float)
                 and isinstance(b := RS.sample(ref, lat + dlat, lon), float) and a > 10 and b > 10]
        return float(np.corrcoef(*zip(*pairs))[0, 1])

    assert agree(0.0) > 0.65 and agree(0.0) > agree(0.05) + 0.05


def test_decode_tdwr_velocity_and_long_range():
    tv = L.decode(TV0.read_bytes())
    assert (tv.code, tv.gates, tv.gate_m, tv.rf_level) == (182, 592, 150.0, 1)
    assert L.product_for(tv).key == "vel" and RS.sample(tv, *CLT) == "RF"
    assert RS.sample(tv, 35.5, -81.2) == 5.5
    tl = L.decode(TZL.read_bytes())
    assert (tl.code, tl.gates, tl.gate_m) == (186, 1390, 300.0) and round(tl.range_m / 1000) == 417
    assert L.product_for(tl).key == "lref" and RS.sample(tl, *CLT) == 11.0


def test_thin_keeps_newest_and_a_frame_every_few_minutes():
    start = datetime(2026, 12, 7, 1, 0, 52, tzinfo=UTC)
    keys = [A.key_for(S.get("TCLT"), "TZ0", start + timedelta(minutes=i)) for i in range(60)]
    kept = A.thin(keys)
    assert kept[-1] == keys[-1] and len(kept) == 20
    assert all(A.key_time(b) - A.key_time(a) >= timedelta(minutes=3) for a, b in pairwise(kept))
    gsp = [A.key_for(S.get("KGSP"), "N0B", start + timedelta(minutes=5 * i)) for i in range(12)]
    assert A.thin(gsp) == gsp  # WSR-88D volumes are already further apart


async def test_load_loop_tdwr():
    http, cache = FakeHttp(), A.ScanCache()
    t = S.get("TCLT")
    frames, failed = await A.load_loop(http, t, P.pick("ref", t), 0, cache, now=TDWR_SCAN + timedelta(minutes=5))
    assert failed == 0 and [k for k, _ in frames] == ["CLT_TZ0_2026_12_07_01_34_57"]
    frames, _ = await A.load_loop(http, t, P.get("lref"), 0, cache, now=TDWR_SCAN + timedelta(minutes=5))
    assert [s.code for _, s in frames] == [186]
    assert await A.load_loop(http, t, P.get("cc"), 0, cache, now=TDWR_SCAN) == ([], 1)  # not made at a TDWR
    # no archive: tgftp's newest, from the TDWR's own directory
    http = FakeHttp({"amazonaws.com/": FetchError("down"), "SI.tclt": (TZ0.read_bytes())})
    frames, _ = await A.load_loop(http, t, P.get("ref"), 0, A.ScanCache(), now=TDWR_SCAN)
    assert [s.code for _, s in frames] == [180] and any("DS.180z0/SI.tclt" in u for u, _ in http.calls)


async def test_tdwr_srm_uses_the_nearest_wsr88d_motion():
    http, cache = FakeHttp(), A.ScanCache()
    motion = await A.storm_motion(http, S.get("TCLT"), TDWR_SCAN, cache)
    assert motion[1] == pytest.approx(240.8) and any("DS.56rm0/SI.kgsp" in u for u, _ in http.calls)
    assert not any("CLT_N0S" in u or "SI.tclt" in u for u, _ in http.calls)
    frames, failed = await A.load_loop(http, S.get("TCLT"), P.get("srm"), 0, cache, now=TDWR_SCAN + timedelta(minutes=2))
    assert failed == 0 and frames[0][1].motion == motion


async def test_tdwr_markers_take_the_newest_volume_before_each_frame():
    http = FakeHttp({"SI.tclt": FetchError("missing", 404)})
    got = await A.load_markers(http, S.get("TCLT"), [TDWR_SCAN], A.ScanCache())
    assert list(got) == [TDWR_SCAN] and len(got[TDWR_SCAN].cells) == 28  # the 01:32:42 tracks
    assert got[TDWR_SCAN].time == TDWR_SCAN
    late = TDWR_SCAN + timedelta(minutes=30)  # too long after any volume: nothing carried
    assert await A.load_markers(http, S.get("TCLT"), [late], A.ScanCache()) == {}
