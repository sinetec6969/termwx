"""A small NEXRAD Level 3 decoder: radial products (packet 16 and run-length AF1F),
from WSR-88D and TDWR sites alike.

Layout (NWS ICD 2620001): an optional WMO/AWIPS text header, then the 18-byte
message header, the 102-byte product description block, and the symbology
block. The 8-bit "digital" products bzip2-compress everything after the
description block. Values are decoded through a 256-entry table built from the
description block's threshold halfwords, so the gate bytes stay raw (that's
what the web map ships to the browser).
"""

from __future__ import annotations

import bz2
import math
import struct
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import cached_property

import numpy as np

from . import products as P

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
HEADER = 120  # message header + product description block, in bytes
KNOTS = {56}  # 4-bit velocity products whose thresholds are in knots
LINEAR = {94, 99, 153, 154, 180, 182, 186}  # min + (level - 2) × increment
SCALED = {159, 161, 163}  # (level - offset) / scale, both float32
COMPRESSED = {94, 99, 153, 154, 159, 161, 163, 180, 182, 186}  # bzip2 when the p8 halfword is 1
VELOCITY = {99, 154, 182}  # level 1 is range folded
GATE_M = {94: 1000.0, 99: 250.0, 153: 250.0, 154: 250.0, 159: 250.0, 161: 250.0, 163: 250.0, 56: 1000.0,
          180: 150.0, 182: 150.0, 186: 300.0}  # 180–186: TDWR


class DecodeError(ValueError):
    pass


@dataclass(eq=False)
class Scan:
    code: int
    lat: float
    lon: float
    height_ft: int
    vcp: int
    elevation: float  # degrees
    time: datetime  # volume scan start, UTC
    azimuths: np.ndarray  # radial start angles, degrees (float32)
    widths: np.ndarray  # radial widths, degrees
    first_gate_m: float
    gate_m: float
    data: np.ndarray  # uint8 levels, shape (radials, gates)
    values: np.ndarray  # float32 value of each level (256), NaN where there's no data
    rf_level: int | None  # the level that means "range folded", if any
    motion: tuple[float, float] | None = None  # storm motion (m/s, degrees it comes FROM); SRM only

    @property
    def radials(self) -> int:
        return self.data.shape[0]

    @property
    def gates(self) -> int:
        return self.data.shape[1]

    @property
    def range_m(self) -> float:
        return self.first_gate_m + self.gates * self.gate_m

    @cached_property
    def lut(self) -> np.ndarray:
        """Radial index for each 0.1° of azimuth (3600 entries), -1 where no radial covers it."""
        lut = np.full(3600, -1, np.int32)
        for i, (a, w) in enumerate(zip(self.azimuths, self.widths)):
            start = round(float(a) * 10) % 3600
            n = max(1, round(float(w) * 10))
            idx = (start + np.arange(n)) % 3600
            lut[idx] = i
        return lut

    def palette(self, product: P.Product) -> np.ndarray:
        """(256, 4) RGBA for this scan's levels, cached per product."""
        cache = self.__dict__.setdefault("_palettes", {})
        if product.key not in cache:
            cache[product.key] = P.palette(product, self.values, self.rf_level)
        return cache[product.key]

    def level_at(self, azimuth: float, range_m: float) -> int | None:
        if range_m < self.first_gate_m:
            return None
        g = int((range_m - self.first_gate_m) // self.gate_m)
        if g >= self.gates:
            return None
        r = int(self.lut[round(azimuth * 10) % 3600])
        return None if r < 0 else int(self.data[r, g])

    def value_at(self, azimuth: float, range_m: float) -> float | str | None:
        """The decoded value at a polar position, "RF" when range folded, None for no data."""
        level = self.level_at(azimuth, range_m)
        if level is None:
            return None
        if self.rf_level is not None and level == self.rf_level:
            return "RF"
        v = float(self.values[level])
        return None if math.isnan(v) else v


def _find_message(b: bytes) -> int:
    """Offset of the message header, skipping any WMO/AWIPS text header."""
    for i in range(min(len(b) - HEADER + 1, 256)):
        if b[i + 18 : i + 20] == b"\xff\xff" and b[i : i + 2] == b[i + 30 : i + 32]:
            return i
    raise DecodeError("no Level 3 message header found")


def _hw(m: bytes, n: int) -> int:
    """Signed halfword n (1-based, as the ICD numbers them)."""
    return struct.unpack_from(">h", m, (n - 1) * 2)[0]


def _int(m: bytes, n: int) -> int:
    return struct.unpack_from(">i", m, (n - 1) * 2)[0]


def _when(days: int, seconds: int) -> datetime:
    return EPOCH + timedelta(days=days - 1, seconds=seconds)


def _values(code: int, m: bytes) -> tuple[np.ndarray, int | None]:
    values = np.full(256, np.nan, np.float32)
    th = [_hw(m, n) for n in range(31, 47)]
    if code in LINEAR:
        lo, inc, n = th[0] / 10.0, th[1] / 10.0, th[2]
        top = min(256, 2 + n)
        values[2:top] = lo + (np.arange(2, top) - 2) * inc
        return values, (1 if code in VELOCITY else None)  # reflectivity has no range folding
    if code in SCALED:
        scale = struct.unpack(">f", struct.pack(">hh", th[0], th[1]))[0]
        offset = struct.unpack(">f", struct.pack(">hh", th[2], th[3]))[0]
        top, lead, trail = th[5], th[6], th[7]
        lo, hi = lead, min(255, top - trail)
        if scale and hi >= lo:
            values[lo : hi + 1] = (np.arange(lo, hi + 1) - offset) / scale
        return values, 1 if lead >= 2 else None
    raise DecodeError(f"product {code} has no value table here")


def _radial16(s: bytes, pos: int) -> tuple[np.ndarray, np.ndarray, np.ndarray, int, int]:
    first, nbins, _i, _j, _scale, nrad = struct.unpack_from(">hhhhhh", s, pos + 2)
    pos += 14
    az = np.empty(nrad, np.float32)
    wd = np.empty(nrad, np.float32)
    data = np.zeros((nrad, nbins), np.uint8)
    for r in range(nrad):
        nbytes, start, delta = struct.unpack_from(">hhh", s, pos)
        pos += 6
        row = np.frombuffer(s, np.uint8, min(nbytes, nbins), pos)
        data[r, : row.size] = row
        az[r], wd[r] = start / 10.0, delta / 10.0
        pos += nbytes + (nbytes & 1)
    return az, wd, data, first, pos


def _radial_rle(s: bytes, pos: int) -> tuple[np.ndarray, np.ndarray, np.ndarray, int, int]:
    first, nbins, _i, _j, _scale, nrad = struct.unpack_from(">hhhhhh", s, pos + 2)
    pos += 14
    az = np.empty(nrad, np.float32)
    wd = np.empty(nrad, np.float32)
    data = np.zeros((nrad, nbins), np.uint8)
    for r in range(nrad):
        nhw, start, delta = struct.unpack_from(">hhh", s, pos)
        pos += 6
        raw = np.frombuffer(s, np.uint8, nhw * 2, pos)
        row = np.repeat(raw & 0x0F, raw >> 4)[:nbins]
        data[r, : row.size] = row
        az[r], wd[r] = start / 10.0, delta / 10.0
        pos += nhw * 2
    return az, wd, data, first, pos


def decode(raw: bytes) -> Scan:
    """Decode a radial Level 3 product (file bytes as served by AWS or tgftp)."""
    try:
        m = raw[_find_message(raw) :]
        code = _hw(m, 1)
        if _hw(m, 16) != code:
            raise DecodeError("message and product codes disagree")
        if code in COMPRESSED and _hw(m, 51) == 1:
            sym = bz2.decompress(m[HEADER:])
        else:
            off = _int(m, 55) * 2
            if off <= 0:
                raise DecodeError("no symbology block")
            sym = m[off:]
        if _hw(sym, 1) != -1 or _hw(sym, 2) != 1:
            raise DecodeError("bad symbology block header")
        pos = 10  # divider, block id, length (int), number of layers
        pos += 6  # layer divider, layer length (int)
        packet = struct.unpack_from(">H", sym, pos)[0]
        if packet == 16:
            az, wd, data, first, _ = _radial16(sym, pos)
            values, rf = _values(code, m)
        elif packet == 0xAF1F:
            az, wd, data, first, _ = _radial_rle(sym, pos)
            values, rf = legacy_values(m)
            if code in KNOTS:
                values = values * np.float32(P.KT_TO_MS)
        else:
            raise DecodeError(f"packet {packet:#x} isn't a radial packet")
        gate = GATE_M.get(code)
        if gate is None:
            raise DecodeError(f"unknown gate size for product {code}")
        return Scan(
            code=code,
            lat=_int(m, 11) / 1000.0,
            lon=_int(m, 13) / 1000.0,
            height_ft=_hw(m, 15),
            vcp=_hw(m, 18),
            elevation=_hw(m, 30) / 10.0,
            time=_when(_hw(m, 21), _int(m, 22)),
            azimuths=az,
            widths=wd,
            first_gate_m=first * gate,
            gate_m=gate,
            data=data,
            values=values,
            rf_level=rf,
            motion=_motion(m) if code == 56 else None,
        )
    except DecodeError:
        raise
    except (struct.error, OSError, EOFError, IndexError, ValueError) as e:  # truncated or corrupt
        raise DecodeError(f"corrupt Level 3 product: {e}") from e


def _motion(m: bytes) -> tuple[float, float] | None:
    """Product 56's average storm motion: speed (0.1 kt) and direction (0.1°) in halfwords 51, 52."""
    speed, direction = _hw(m, 51) / 10.0, _hw(m, 52) / 10.0
    if speed < 0 or not 0 <= direction <= 360:
        return None
    return speed * P.KT_TO_MS, direction


def storm_relative(scan: Scan, motion: tuple[float, float]) -> Scan:
    """Velocity with the storm's own motion taken out, so rotation stands out.

    Each radial's radial component of the storm motion is subtracted by shifting its
    gate levels a whole number of steps, so the result keeps the velocity scan's
    value table (0.5 m/s steps for the super-res product) and the raw bytes still work
    as a texture on the web map.
    """
    speed, from_deg = motion
    toward = math.radians((from_deg + 180.0) % 360.0)
    good = ~np.isnan(scan.values)
    if scan.rf_level is not None:
        good[scan.rf_level] = False
    levels = np.flatnonzero(good)
    if levels.size < 2:
        return replace(scan, motion=motion)
    lo, hi = int(levels[0]), int(levels[-1])
    step = float(scan.values[lo + 1] - scan.values[lo])  # linear products: a fixed increment
    centers = np.radians(scan.azimuths.astype(np.float64) + scan.widths / 2.0)
    away = speed * np.cos(centers - toward)  # m/s of storm motion along each radial, away from the radar
    shift = np.round(away / step).astype(np.int16)[:, None]
    data = scan.data.astype(np.int16)
    valid = good[scan.data]
    out = np.where(valid, np.clip(data - shift, lo, hi), data).astype(np.uint8)
    return replace(scan, data=out, motion=motion)


def legacy_values(m: bytes) -> tuple[np.ndarray, int | None]:
    """4-bit products: each of the 16 threshold halfwords is a flag byte + value byte."""
    values = np.full(256, np.nan, np.float32)
    rf = None
    for i, n in enumerate(range(31, 47)):
        hw = _hw(m, n) & 0xFFFF
        flags, v = hw >> 8, hw & 0xFF
        if flags & 0x80:  # a code, not a number: 1 = TH, 2 = ND, 3 = RF
            if v == 3:
                rf = i
            continue
        val = float(v)
        if flags & 0x20:
            val /= 10.0
        elif flags & 0x10:
            val /= 20.0
        if flags & 0x01:
            val = -val
        values[i] = val
    return values, rf



def product_for(scan: Scan) -> P.Product | None:
    return P.for_code(scan.code)
