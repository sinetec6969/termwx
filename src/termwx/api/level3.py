"""NEXRAD Level 3 products: the public AWS archive (unidata-nexrad-level3) for
the loop, NWS tgftp for the newest scan when the archive can't be listed. No key.

Archive objects are named SSS_PPP_YYYY_MM_DD_HH_MM_SS and never change, so
decoded scans are kept in an LRU by name and each refresh only downloads what's new.

Storm markers (storms.py) come per frame too: storm tracks (NST) and mesocyclones (NMD)
from the archive by the frame's volume time; hail (NHI) and TVS (NTV) aren't archived
any more, so those are tgftp's newest, on the frame of the same volume.

Storm-relative velocity is built from the velocity scans: each frame takes the storm
motion from the matching product 56 (N0S) object, or tgftp's newest one, and the
result is cached under "<velocity key>~srm". TDWRs make no product 56, so theirs
use the nearest WSR-88D's.

TDWR scans come from the same archive under their own ids (CLT_TZ0_… for TCLT);
products.Product.ids_for picks them. A TDWR scans its lowest tilt every minute, so
loops are thinned to a frame per MIN_STEP, and its storm markers come at volume times
of their own, so each frame gets the newest ones at or before it.
"""

from __future__ import annotations

import asyncio
import re
import time
import xml.etree.ElementTree as ET
from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from typing import Any

from ..nexrad import level3 as L3
from ..nexrad import sites as S
from ..nexrad import storms as ST
from ..nexrad.products import Product
from ..nexrad.sites import Site
from .http import FetchError, Http

AWS = "https://unidata-nexrad-level3.s3.amazonaws.com"
TGFTP = "https://tgftp.nws.noaa.gov/SL.us008001/DF.of/DC.radar/DS.{ds}/SI.{site}/sn.last"
LOOP = timedelta(hours=1)
MIN_STEP = timedelta(minutes=3) - timedelta(seconds=15)  # ≤ ~20 frames an hour; WSR-88D volumes are 4–10 min
CONCURRENCY = 4
ERRORS = (FetchError, L3.DecodeError, ET.ParseError, ValueError)
MOTION_ID, MOTION_DS = "N0S", "56rm0"  # product 56, whose header carries the storm motion
MOTION_TTL = 300.0
ARCHIVED_MARKERS = {"NST": "58sti", "NMD": "141md"}  # archive id → tgftp dir (for the newest volume)
LATEST_MARKERS = {"NHI": "p59hi", "NTV": "61tvs"}  # tgftp only
LATEST_TTL = 60.0
MARKERS_CARRY = timedelta(minutes=10)
_KEY = re.compile(r"^([A-Z0-9]{3})_([A-Z0-9]{3})_(\d{4})_(\d\d)_(\d\d)_(\d\d)_(\d\d)_(\d\d)$")


def key_time(key: str) -> datetime | None:
    m = _KEY.match(key)
    if not m:
        return None
    y, mo, d, h, mi, s = (int(g) for g in m.groups()[2:])
    return datetime(y, mo, d, h, mi, s, tzinfo=UTC)


def key_for(site: Site, product_id: str, when: datetime) -> str:
    return f"{site.l3_id}_{product_id}_{when.astimezone(UTC):%Y_%m_%d_%H_%M_%S}"


def parse_listing(xml: str) -> tuple[list[str], str | None]:
    """(object keys, continuation token or None) from an S3 ListObjectsV2 response."""
    root = ET.fromstring(xml)
    ns = {"s3": root.tag.split("}")[0].strip("{")} if root.tag.startswith("{") else {}
    q = (lambda t: f"s3:{t}") if ns else (lambda t: t)
    keys = [k.text for k in root.iterfind(f"{q('Contents')}/{q('Key')}", ns) if k.text]
    tok = root.find(q("NextContinuationToken"), ns)
    truncated = root.find(q("IsTruncated"), ns)
    more = truncated is not None and (truncated.text or "").lower() == "true"
    return keys, (tok.text if more and tok is not None else None)


async def list_keys(http: Http, site: Site, product_id: str, since: datetime, until: datetime) -> list[str]:
    """Archive keys for one product between since and until, oldest first."""
    since, until = since.astimezone(UTC), until.astimezone(UTC)
    out: list[str] = []
    day = since.date()
    while day <= until.date():
        prefix = f"{site.l3_id}_{product_id}_{day:%Y_%m_%d}"
        params = {"list-type": "2", "prefix": prefix}
        if day == since.date():
            params["start-after"] = key_for(site, product_id, since)
        for _ in range(10):  # pages of 1000; a day of one product is ~300 keys
            keys, token = parse_listing(await http.get_text(AWS + "/", params=params))
            out += keys
            if not token:
                break
            params = {"list-type": "2", "prefix": prefix, "continuation-token": token}
        day += timedelta(days=1)
    return sorted(k for k in out if (t := key_time(k)) is not None and since <= t <= until)


class ScanCache:
    """LRU of decoded scans (and storm markers) keyed by archive object name."""

    def __init__(self, maxsize: int = 80):
        self.maxsize = maxsize
        self._d: OrderedDict[str, Any] = OrderedDict()
        self.motions: dict[str, tuple[float, tuple[float, float]]] = {}  # site → (monotonic, tgftp's motion)
        self.latest: dict[tuple[str, str], tuple[float, ST.Markers | None]] = {}  # (site, tgftp dir) → (monotonic, markers)

    def get(self, key: str) -> Any:
        scan = self._d.get(key)
        if scan is not None:
            self._d.move_to_end(key)
        return scan

    def put(self, key: str, scan: Any) -> None:
        self._d[key] = scan
        self._d.move_to_end(key)
        while len(self._d) > self.maxsize:
            self._d.popitem(last=False)

    def __contains__(self, key: str) -> bool:
        return key in self._d

    def __len__(self) -> int:
        return len(self._d)


async def fetch_scan(http: Http, key: str, cache: ScanCache | None = None) -> L3.Scan:
    if cache is not None and (hit := cache.get(key)) is not None:
        return hit
    raw = await http.get_bytes(f"{AWS}/{key}")
    scan = await asyncio.to_thread(L3.decode, raw)
    if cache is not None:
        cache.put(key, scan)
    return scan


class NoMotion(ValueError):
    pass


async def storm_motion(http: Http, site: Site, when: datetime, cache: ScanCache) -> tuple[float, float]:
    """(m/s, degrees from) for one volume scan: its own product 56, else tgftp's newest.

    A TDWR borrows the nearest WSR-88D's: its volumes don't line up with the TDWR's, so
    that's tgftp's newest (storm motion changes slowly next to an hour's loop).
    """
    if site.tdwr:
        site = S.nearest(site.lat, site.lon)
    else:
        try:
            scan = await fetch_scan(http, key_for(site, MOTION_ID, when), cache)
            if scan.motion is not None:
                return scan.motion
        except ERRORS:
            pass
    hit = cache.motions.get(site.id)
    if hit is not None and time.monotonic() - hit[0] < MOTION_TTL:
        return hit[1]
    try:
        raw = await http.get_bytes(TGFTP.format(ds=MOTION_DS, site=site.id.lower()))
        motion = (await asyncio.to_thread(L3.decode, raw)).motion
    except ERRORS as e:
        raise NoMotion(f"no storm motion for {site.id}: {e}") from e
    if motion is None:
        raise NoMotion(f"no storm motion for {site.id}")
    cache.motions[site.id] = (time.monotonic(), motion)
    return motion


async def fetch_product_scan(http: Http, key: str, product: Product, cache: ScanCache) -> L3.Scan:
    """The scan behind `key` as `product` shows it: the archive object, or derived from it."""
    if not product.derived:
        return await fetch_scan(http, key, cache)
    dkey = f"{key}~{product.derived}"
    if (hit := cache.get(dkey)) is not None:
        return hit
    base = await fetch_scan(http, key, cache)
    site = S.get(key[:3])
    if site is None:
        raise NoMotion(f"unknown site in {key}")
    motion = await storm_motion(http, site, base.time, cache)
    scan = await asyncio.to_thread(L3.storm_relative, base, motion)
    cache.put(dkey, scan)
    return scan


async def fetch_latest_tgftp(http: Http, site: Site, product: Product, tilt: int = 0) -> L3.Scan:
    names = product.tgftp_for(site)
    if not names:
        raise FetchError(f"{site.id} doesn't make {product.name}")
    ds = names[min(tilt, len(names) - 1)]
    raw = await http.get_bytes(TGFTP.format(ds=ds, site=site.id.lower()))
    return await asyncio.to_thread(L3.decode, raw)


async def load_loop(
    http: Http, site: Site, product: Product, tilt: int, cache: ScanCache,
    now: datetime | None = None, span: timedelta = LOOP,
) -> tuple[list[tuple[str, L3.Scan]], int]:
    """The last `span` of scans for one product and tilt, oldest first, plus how many failed.

    Falls back to tgftp's newest scan when the archive can't be listed.
    """
    now = now or datetime.now(UTC)
    ids = product.ids_for(site)
    if not ids:
        return [], 1
    pid = ids[min(tilt, len(ids) - 1)]
    try:
        keys = await list_keys(http, site, pid, now - span, now + timedelta(minutes=5))
    except ERRORS:
        keys = []
    if not keys:
        try:
            scan = await fetch_latest_tgftp(http, site, product, tilt)
        except ERRORS:
            return [], 1
        key = key_for(site, pid, scan.time)
        cache.put(key, scan)
        if product.derived:
            try:
                scan = await fetch_product_scan(http, key, product, cache)
            except ERRORS:
                return [], 1
        return [(key, scan)], 0

    sem = asyncio.Semaphore(CONCURRENCY)
    got: dict[str, L3.Scan] = {}
    failures = 0

    async def one(key: str) -> None:
        nonlocal failures
        async with sem:
            try:
                got[key] = await fetch_product_scan(http, key, product, cache)
            except ERRORS:
                failures += 1

    await asyncio.gather(*(one(k) for k in thin(keys)))
    return [(k, got[k]) for k in keys if k in got], failures


def thin(keys: list[str], step: timedelta = MIN_STEP) -> list[str]:
    """Keys at least `step` apart, keeping the newest (TDWR's lowest tilt comes every minute)."""
    out: list[str] = []
    last: datetime | None = None
    for k in reversed(keys):
        t = key_time(k)
        if t is None:
            continue
        if last is None or last - t >= step:
            out.append(k)
            last = t
    return out[::-1]


async def _latest_markers(http: Http, site: Site, ds: str, cache: ScanCache) -> ST.Markers | None:
    hit = cache.latest.get((site.id, ds))
    if hit is not None and time.monotonic() - hit[0] < LATEST_TTL:
        return hit[1]
    try:
        raw = await http.get_bytes(TGFTP.format(ds=ds, site=site.id.lower()))
        markers: ST.Markers | None = await asyncio.to_thread(ST.decode, raw)
    except ERRORS:
        markers = None
    cache.latest[(site.id, ds)] = (time.monotonic(), markers)
    return markers


async def _archived_markers(http: Http, key: str, cache: ScanCache) -> ST.Markers | None:
    hit = cache.get(key)
    if hit is not None:
        return hit
    try:
        raw = await http.get_bytes(f"{AWS}/{key}")
        markers = await asyncio.to_thread(ST.decode, raw)
    except ERRORS:
        return None  # not there (yet): the newest volume's are often a minute behind its scans
    cache.put(key, markers)
    return markers


async def load_markers(http: Http, site: Site, times: list[datetime], cache: ScanCache) -> dict[datetime, ST.Markers]:
    """Storm markers for each frame time (volume scan start). Frames with none are left out."""
    if not times:
        return {}
    if site.tdwr:
        return await _tdwr_markers(http, site, times, cache)
    sem = asyncio.Semaphore(CONCURRENCY)
    parts: dict[datetime, ST.Markers] = {t: ST.Markers(t) for t in times}
    found: set[tuple[str, datetime]] = set()

    async def archived(pid: str, when: datetime) -> None:
        async with sem:
            got = await _archived_markers(http, key_for(site, pid, when), cache)
        if got is not None:
            parts[when] = parts[when].merge(got)
            found.add((pid, when))

    await asyncio.gather(*(archived(pid, t) for pid in ARCHIVED_MARKERS for t in times))
    newest = max(times)
    # tgftp: hail and TVS always; tracks and mesos when the archive doesn't have the newest volume's yet
    wanted = {**LATEST_MARKERS, **{pid: ds for pid, ds in ARCHIVED_MARKERS.items() if (pid, newest) not in found}}
    latest = await asyncio.gather(*(_latest_markers(http, site, ds, cache) for ds in wanted.values()))
    for pid, got in zip(wanted, latest, strict=True):
        # tgftp's newest may be a volume the archive already gave us: don't count it twice
        if got is not None and got.time in parts and (pid, got.time) not in found:
            parts[got.time] = parts[got.time].merge(got)
    # The algorithms' products land a minute or two after their scan: until then a frame
    # keeps the previous volume's markers, if that's recent.
    out: dict[datetime, ST.Markers] = {}
    last: ST.Markers | None = None
    for t in sorted(parts):
        m = parts[t]
        if m:
            out[t] = last = m
        elif last is not None and last.time is not None and t - last.time <= MARKERS_CARRY:
            out[t] = last
    return out


async def _tdwr_markers(http: Http, site: Site, times: list[datetime], cache: ScanCache) -> dict[datetime, ST.Markers]:
    """A TDWR's markers: its tracks and mesocyclones come every few minutes at volume times
    that never match a frame's, so each frame gets the newest of each kind at or before it."""
    since, until = min(times) - MARKERS_CARRY, max(times) + timedelta(minutes=5)
    sem = asyncio.Semaphore(CONCURRENCY)

    async def listing(pid: str) -> list[str]:
        try:
            return await list_keys(http, site, pid, since, until)
        except ERRORS:
            return []

    async def one(key: str) -> ST.Markers | None:
        async with sem:
            return await _archived_markers(http, key, cache)

    by_kind: dict[str, list[ST.Markers]] = {}
    listed = await asyncio.gather(*(listing(pid) for pid in ARCHIVED_MARKERS))
    for pid, keys in zip(ARCHIVED_MARKERS, listed, strict=True):
        got = await asyncio.gather(*(one(k) for k in keys))
        by_kind[pid] = [m for m in got if m is not None and m.time is not None]
    tgftp = {**ARCHIVED_MARKERS, **LATEST_MARKERS}
    latest = await asyncio.gather(*(_latest_markers(http, site, ds, cache) for ds in tgftp.values()))
    for pid, got in zip(tgftp, latest, strict=True):
        have = by_kind.setdefault(pid, [])
        if got is not None and got.time is not None and all(m.time != got.time for m in have):
            have.append(got)
    out: dict[datetime, ST.Markers] = {}
    for t in times:
        frame = ST.Markers(t)
        for sets in by_kind.values():
            before = [m for m in sets if m.time <= t and t - m.time <= MARKERS_CARRY]
            if before:
                frame = frame.merge(max(before, key=lambda m: m.time))
        if frame:
            out[t] = frame
    return out
