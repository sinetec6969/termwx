from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from termwx import aviation
from termwx.api.http import FetchError

FIXTURES = Path(__file__).parent / "fixtures"
# The AWC/NWS aviation fixtures were recorded around this time.
FIXTURE_NOW = datetime(2026, 10, 7, 16, 10, tzinfo=timezone.utc)


def load(name: str):
    return json.loads((FIXTURES / name).read_text())


def load_text(name: str) -> str:
    return (FIXTURES / name).read_text()


@pytest.fixture(autouse=True)
def no_notam_credentials(monkeypatch):
    """Never reach the real FAA NMS from tests, whatever the developer's environment holds."""
    from termwx.api import faa_notam

    for var in (faa_notam.ENV_ID, faa_notam.ENV_SECRET, faa_notam.ENV_SERVER):
        monkeypatch.delenv(var, raising=False)
    faa_notam.forget_token()


@pytest.fixture(autouse=True)
def isolated_cache(monkeypatch, tmp_path):
    """Keep tests away from the developer's real ~/.cache/termwx (e.g. the saved satellite TLEs)."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg-cache"))


@pytest.fixture(autouse=True)
def pinned_aviation_clock(monkeypatch):
    """Ages, validity windows and expiry are computed against the fixtures' recording time."""
    monkeypatch.setattr(aviation, "utcnow", lambda: FIXTURE_NOW)


ROUTES = [
    ("spc.noaa.gov/products/outlook/day1otlk_cat", "spc_day1otlk_cat.json"),  # 2021-03-25: a high risk
    ("api/1/nws/spc_mcd", "iem_spc_mcd.json"),
    ("geojson/lsr.geojson", "iem_lsr.json"),
    ("geocoding-api.open-meteo.com", "geocode.json"),
    ("air-quality-api.open-meteo.com", "aqi.json"),
    ("api.open-meteo.com/v1/forecast", "openmeteo.json"),
    ("api.weather.gov/alerts", "nws_alerts.json"),
    ("USCOMP/n0q_0.json", "iem_n0q_latest.json"),
    ("noaa-scales.json", "scales.json"),
    ("noaa-planetary-k-index-forecast.json", "kp.json"),
    ("rtsw_wind_1m.json", "rtsw_wind.json"),
    ("rtsw_mag_1m.json", "rtsw_mag.json"),
    ("solar-wind-mag-field.json", "mag.json"),
    ("xray-flares-latest.json", "flares.json"),
    ("10cm-flux.json", "f107.json"),
    ("products/alerts.json", "swpc_alerts.json"),
    ("ovation_aurora_latest.json", "aurora.json"),
    ("prop.kc2g.com/api/stations.json", "kc2g_stations.json"),
    ("aviationweather.gov/api/data/stationinfo", "awc_stationinfo.json"),
    ("aviationweather.gov/api/data/airport", "awc_airport.json"),
    ("aviationweather.gov/api/data/metar", "awc_metar.json"),
    ("aviationweather.gov/api/data/taf", "awc_taf.json"),
    ("aviationweather.gov/api/data/pirep", "awc_pirep.json"),
    ("aviationweather.gov/api/data/airsigmet", "awc_airsigmet.json"),
    ("aviationweather.gov/api/data/isigmet", "awc_isigmet.json"),
    ("aviationweather.gov/api/data/gairmet", "awc_gairmet.json"),
    ("aviationweather.gov/api/data/airmet", "awc_airmet_ak.geojson.json"),
    ("aviationweather.gov/api/data/cwa", "awc_cwa.json"),
    ("api.weather.gov/points/", "nws_points.json"),
    ("api.weather.gov/products/types/AFD", "nws_afd_list.json"),
    ("api.weather.gov/products/", "nws_afd.json"),
    ("tfr.faa.gov/geoserver/TFR/ows", "faa_tfr_wfs.json"),
    ("db.satnogs.org/api/transmitters", "satnogs_transmitters.json"),
    ("db.satnogs.org/api/satellites", "satnogs_satellites.json"),
]
TEXT_ROUTES = [
    ("drap_global_frequencies.txt", "drap_global_frequencies.txt"),
    ("aviationweather.gov/api/data/windtemp", "awc_windtemp_us.txt"),
    ("tfr.faa.gov/download/detail_6_9169.xml", "faa_tfr_detail_6_9169.xml"),
    ("tfr.faa.gov/download/detail_6_4348.xml", "faa_tfr_detail_6_4348.xml"),
    # GRLevelX placefiles (tests/fixtures/placefiles): example.org/feeds/<name> serves <name>
    ("example.org/feeds/test.txt", "placefiles/synthetic.txt"),
    ("example.org/feeds/l3attr.txt", "placefiles/iem_l3attr.txt"),
    ("example.org/feeds/asos.txt", "placefiles/iem_asos.txt"),
    ("example.org/feeds/tml.txt", "placefiles/iem_time_mot_loc.txt"),
]


def celestrak(params: dict) -> str:
    """CelesTrak gp.php: the trimmed amateur group, or one CATNR (unknown ones say so, as the real API does)."""
    if params.get("GROUP") == "amateur":
        return load_text("celestrak_amateur.tle")
    path = FIXTURES / f"celestrak_catnr_{params.get('CATNR')}.tle"
    return path.read_text() if path.exists() else "No GP data found"


def s3_listing(params: dict) -> str:
    """An S3 ListObjectsV2 page over the recorded Level 3 products in fixtures/l3."""
    prefix, after = params.get("prefix", ""), params.get("start-after", "")
    keys = sorted(f.name for f in (FIXTURES / "l3").iterdir()
                  if f.name.startswith(prefix) and f.name > after and "_" in f.name and "." not in f.name)
    body = "".join(f"<Contents><Key>{k}</Key></Contents>" for k in keys)
    return ('<?xml version="1.0" encoding="UTF-8"?><ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
            f"<Prefix>{prefix}</Prefix><KeyCount>{len(keys)}</KeyCount><IsTruncated>false</IsTruncated>{body}"
            "</ListBucketResult>")


class FakeHttp:
    """Serves fixtures instead of the network and records requests."""

    def __init__(self, overrides: dict | None = None):
        self.calls: list[tuple[str, dict | None]] = []
        self.overrides = overrides or {}

    async def get_json(self, url, params=None, headers=None, cache=True):
        self.calls.append((url, params))
        for needle, value in self.overrides.items():
            if needle in url:
                if isinstance(value, Exception):
                    raise value
                return value, False
        if "ipinfo.io" in url:
            return {"city": "Charlotte", "region": "North Carolina", "country": "US", "loc": "35.2271,-80.8431"}, False
        if "api.weather.gov/alerts" in url and (params or {}).get("area"):
            return load("nws_area_alerts.json"), False  # the radar map's state-wide query
        for needle, fixture in ROUTES:
            if needle in url:
                return load(fixture), False
        raise FetchError(f"no fixture for {url}")

    async def get_bytes(self, url, params=None):
        self.calls.append((url, params))
        for needle, value in self.overrides.items():
            if needle in url:
                if isinstance(value, Exception):
                    raise value
                return value
        if ("example.org/feeds/" in url or "request/grx/" in url) and (FIXTURES / "placefiles" / url.rsplit("/", 1)[-1]).is_file():
            return (FIXTURES / "placefiles" / url.rsplit("/", 1)[-1]).read_bytes()  # placefile icon sheets
        if "mesonet.agron.iastate.edu/cache/tile.py" in url:
            return (FIXTURES / "iem_n0q_5_7_12.png").read_bytes()  # one stormy tile, everywhere
        if "unidata-nexrad-level3" in url:
            path = FIXTURES / "l3" / url.rsplit("/", 1)[-1]
            if path.is_file():
                return path.read_bytes()
        if "tgftp.nws.noaa.gov" in url and "/DC.radar/" in url:  # the newest scan, whatever the clock says
            if "/DS.p59hi/" in url:
                return hail_product()
            if "/DS.61tvs/" in url:
                return tvs_product()
            tdwr = {"/DS.180z": "CLT_TZ0_2026_12_07_01_34_57", "/DS.182v": "CLT_TV0_2026_12_07_01_34_57",
                    "/DS.186zl": "CLT_TZL_2026_12_07_01_35_34"}
            name = next((f for ds, f in tdwr.items() if ds in url), None)
            if name:
                return (FIXTURES / "l3" / name).read_bytes()
            tgftp = {"/DS.p99v": "N0G", "/DS.56rm": "N0S", "/DS.161c": "N0C", "/DS.159x": "N0X", "/DS.163k": "N0K",
                     "/DS.58sti": "NST", "/DS.141md": "NMD"}
            product = next((pid for ds, pid in tgftp.items() if ds in url), "N0B")
            return (FIXTURES / "l3" / f"GSP_{product}_2026_12_07_01_34_11").read_bytes()
        raise FetchError(f"no fixture for {url}")

    async def get_text(self, url, params=None, headers=None):
        self.calls.append((url, params))
        for needle, value in self.overrides.items():
            if needle in url:
                if isinstance(value, Exception):
                    raise value
                return value
        if "celestrak.org" in url:
            return celestrak(params or {})
        if "unidata-nexrad-level3" in url:
            return s3_listing(params or {})
        raise FetchError(f"no fixture for {url}")

    async def get_text_cached(self, url, params=None, headers=None):
        self.calls.append((url, params))
        for needle, value in self.overrides.items():
            if needle in url:
                if isinstance(value, Exception):
                    raise value
                return value or "", False
        for needle, fixture in TEXT_ROUTES:
            if needle in url:
                return load_text(fixture), False
        raise FetchError(f"no fixture for {url}")

    async def aclose(self):
        pass


@pytest.fixture
def fake_http():
    return FakeHttp()


__all__ = ["FIXTURE_NOW", "FakeHttp", "FetchError", "load", "load_text"]


# ── storm products for the KGSP fixture volume ───────────────────────────────
# Hail and TVS products haven't been archived since 2021, so these are built: a real hail
# product (KBMX, 2021-07-30) re-stamped as KGSP's 2026-12-07 01:34:11 volume, and a
# minimal TVS product with one TVS and one elevated TVS.
KGSP = (34.883, -82.22)
VOLUME = datetime(2026, 12, 7, 1, 34, 11, tzinfo=timezone.utc)
TVS_IJ = ((120, 200), (-80, 40))  # 1/4 km east, north of the radar: a TVS, then an elevated one


def restamp(raw: bytes, when: datetime = VOLUME, lat: float = KGSP[0], lon: float = KGSP[1], code: int | None = None) -> bytes:
    import struct

    from termwx.nexrad import level3 as L3

    m = bytearray(raw[L3._find_message(raw) :])
    struct.pack_into(">ii", m, 20, round(lat * 1000), round(lon * 1000))  # halfwords 11–14
    secs = int((when - datetime(1970, 1, 1, tzinfo=timezone.utc)).total_seconds())
    struct.pack_into(">hi", m, 40, secs // 86400 + 1, secs % 86400)  # volume date and time, halfwords 21–23
    if code is not None:
        struct.pack_into(">h", m, 0, code)
        struct.pack_into(">h", m, 30, code)
    return bytes(m)


def hail_product() -> bytes:
    return restamp((FIXTURES / "l3" / "BMX_NHI_2021_07_30_23_00_06").read_bytes())


def tvs_product() -> bytes:
    import struct

    head = bytearray(restamp((FIXTURES / "l3" / "BMX_NHI_2021_07_30_23_00_06").read_bytes(), code=61)[:120])
    struct.pack_into(">iii", head, 108, 60, 0, 0)  # symbology right after the header; no text blocks
    packets = b"".join(struct.pack(">HHhh", c, 4, i, j) for c, (i, j) in zip((12, 26), TVS_IJ))
    layer = struct.pack(">hi", -1, len(packets)) + packets
    block = struct.pack(">hhih", -1, 1, 10 + len(layer), 1) + layer
    return bytes(head) + block
