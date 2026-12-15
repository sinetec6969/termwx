"""Level 3 radar products termwx shows, and their color tables.

Each product lists its AWS/AWIPS ids and NWS tgftp directory names by tilt
(tilt 0 is the lowest elevation the radar scanned for that product). tgftp
only has the super-res N0B/N0G for a handful of sites, so its fallback is the
standard-resolution version of the same product (94 and 99), which every site has. Decoded
values are in the product's native units: dBZ, m/s, unitless CC, dB, °/km.

TDWR sites file the same kinds of product under other ids and codes (TZ0–TZ2
reflectivity, 180; TV0–TV2 velocity, 182; 150 m gates out to 90 km), plus a
long-range reflectivity (TZL, 186) out to 417 km, and no dual-pol. Each product
lists its TDWR ids too; one with none isn't offered at a TDWR (see for_site).

Storm-relative velocity is derived, not downloaded: the archive only has the old
4-bit, 1 km SRM (product 56) and only at the lowest tilt, so termwx takes the
super-res velocity at any tilt and subtracts the storm motion that product 56
reports (see level3.storm_relative), the way Supercell Wx does. TDWRs don't make
product 56, so theirs takes the nearest WSR-88D's storm motion.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from itertools import pairwise
from typing import TYPE_CHECKING

import numpy as np

from ..radar import MIN_DBZ, N0Q_PALETTE

if TYPE_CHECKING:
    from .sites import Site

RGB = tuple[int, int, int]
RF_COLOR = (119, 0, 125)  # range folded: the classic purple
KT_TO_MS = 0.514444
MS_TO_KT = 1.0 / KT_TO_MS


@dataclass(frozen=True)
class Product:
    key: str  # short id used in config and URLs
    name: str
    code: int  # Level 3 product code (the archive's; the tgftp fallback may be a lower-res sibling)
    units: str
    ids: tuple[str, ...]  # AWS / AWIPS product id per tilt ("N0B", "N1B", …)
    tgftp: tuple[str, ...]  # tgftp DS.<dir> per tilt: the fallback when the AWS archive can't be listed
    gate_m: float
    stops: tuple[tuple[float, RGB], ...] = ()  # piecewise-linear color table; empty → reflectivity table
    min_value: float | None = None  # hide values below this (clutter, clear air)
    legend: tuple[float, ...] = ()
    shows_rf: bool = False  # draw range-folded gates
    decimals: int = 1  # how precisely to show a sampled value
    derived: str | None = None  # computed from another product's scans ("srm": velocity − storm motion)
    short: str = ""  # for narrow menus; defaults to the name
    tdwr: tuple[str, ...] = ()  # the same per tilt at a TDWR; empty: not made there
    tdwr_tgftp: tuple[str, ...] = ()

    @property
    def short_name(self) -> str:
        return self.short or self.name

    @property
    def reflectivity(self) -> bool:
        """Drawn with the dBZ table, so the IEM mosaic can carry on past the site's range."""
        return not self.stops

    @property
    def tilts(self) -> int:
        return len(self.ids)

    def ids_for(self, site: Site | None) -> tuple[str, ...]:
        return self.tdwr if site is not None and site.tdwr else self.ids

    def tgftp_for(self, site: Site | None) -> tuple[str, ...]:
        return self.tdwr_tgftp if site is not None and site.tdwr else self.tgftp

    def tilts_for(self, site: Site | None) -> int:
        return len(self.ids_for(site))

    def available(self, site: Site | None) -> bool:
        return bool(self.ids_for(site))

    def color(self, value: float) -> RGB | None:
        if math.isnan(value) or (self.min_value is not None and value < self.min_value):
            return None
        if not self.stops:
            i = max(0, min(255, round((value + 32) * 2)))
            return tuple(N0Q_PALETTE[i * 3 : i * 3 + 3])  # type: ignore[return-value]
        return interpolate(self.stops, value)


def interpolate(stops: tuple[tuple[float, RGB], ...], v: float) -> RGB:
    if v <= stops[0][0]:
        return stops[0][1]
    for (v0, c0), (v1, c1) in pairwise(stops):
        if v <= v1:
            t = (v - v0) / (v1 - v0) if v1 > v0 else 0.0
            return tuple(round(a + (b - a) * t) for a, b in zip(c0, c1))  # type: ignore[return-value]
    return stops[-1][1]


VELOCITY_STOPS: tuple[tuple[float, RGB], ...] = (  # m/s; negative is toward the radar
    (-64.0, (0, 220, 255)),
    (-45.0, (0, 255, 70)),
    (-25.0, (0, 170, 0)),
    (-10.0, (40, 110, 40)),
    (-1.0, (95, 120, 95)),
    (0.0, (120, 120, 120)),
    (1.0, (120, 95, 95)),
    (10.0, (120, 30, 30)),
    (25.0, (200, 0, 0)),
    (45.0, (255, 60, 60)),
    (64.0, (255, 210, 120)),
)
CC_STOPS: tuple[tuple[float, RGB], ...] = (
    (0.2, (30, 30, 90)),
    (0.45, (70, 70, 190)),
    (0.6, (80, 170, 230)),
    (0.75, (90, 220, 90)),
    (0.85, (240, 230, 60)),
    (0.92, (250, 150, 40)),
    (0.96, (230, 40, 40)),
    (1.0, (160, 20, 70)),
    (1.05, (255, 180, 220)),
)
ZDR_STOPS: tuple[tuple[float, RGB], ...] = (
    (-4.0, (60, 60, 60)),
    (-2.0, (120, 120, 120)),
    (0.0, (205, 205, 205)),
    (0.5, (60, 60, 200)),
    (1.0, (70, 170, 220)),
    (1.5, (60, 200, 90)),
    (2.0, (130, 230, 60)),
    (2.5, (250, 240, 60)),
    (3.0, (250, 170, 40)),
    (4.0, (240, 60, 40)),
    (5.0, (190, 20, 60)),
    (6.0, (240, 120, 200)),
    (8.0, (255, 255, 255)),
)
KDP_STOPS: tuple[tuple[float, RGB], ...] = (
    (-2.0, (80, 80, 80)),
    (0.0, (140, 140, 140)),
    (0.5, (90, 90, 200)),
    (1.0, (70, 170, 220)),
    (2.0, (60, 200, 90)),
    (3.0, (250, 240, 60)),
    (5.0, (250, 140, 40)),
    (7.0, (230, 40, 40)),
    (10.0, (255, 120, 220)),
)

TDWR_REF, TDWR_REF_DS = ("TZ0", "TZ1", "TZ2"), ("180z0", "180z1", "180z2")
TDWR_VEL, TDWR_VEL_DS = ("TV0", "TV1", "TV2"), ("182v0", "182v1", "182v2")

PRODUCTS: dict[str, Product] = {
    p.key: p
    for p in (
        Product("ref", "Reflectivity", 153, "dBZ", ("N0B", "N1B", "N2B", "N3B"),
                ("p94r0", "p94r1", "p94r2", "p94r3"), 250.0, min_value=MIN_DBZ,
                legend=(10, 20, 30, 40, 50, 60, 70), tdwr=TDWR_REF, tdwr_tgftp=TDWR_REF_DS),
        Product("lref", "Long Range Reflectivity", 186, "dBZ", (), (), 300.0, min_value=MIN_DBZ,
                legend=(10, 20, 30, 40, 50, 60, 70), short="LR Reflectivity", tdwr=("TZL",), tdwr_tgftp=("186zl",)),
        Product("vel", "Velocity", 154, "m/s", ("N0G", "N1G"), ("p99v0", "p99v1"), 250.0,
                VELOCITY_STOPS, legend=(-50, -30, -10, 0, 10, 30, 50), shows_rf=True,
                tdwr=TDWR_VEL, tdwr_tgftp=TDWR_VEL_DS),
        Product("srm", "Storm Relative Velocity", 154, "m/s", ("N0G", "N1G"), ("p99v0", "p99v1"), 250.0,
                VELOCITY_STOPS, legend=(-50, -30, -10, 0, 10, 30, 50), shows_rf=True, derived="srm", short="SR Velocity",
                tdwr=TDWR_VEL, tdwr_tgftp=TDWR_VEL_DS),
        Product("cc", "Correlation Coefficient", 161, "", ("N0C", "N1C", "N2C", "N3C"),
                ("161c0", "161c1", "161c2", "161c3"), 250.0, CC_STOPS,
                legend=(0.2, 0.6, 0.8, 0.9, 0.95, 0.98, 1.0), decimals=2, short="CC"),
        Product("zdr", "Differential Reflectivity", 159, "dB", ("N0X", "N1X", "N2X", "N3X"),
                ("159x0", "159x1", "159x2", "159x3"), 250.0, ZDR_STOPS,
                legend=(-2, 0, 1, 2, 3, 4, 6), short="ZDR"),
        Product("kdp", "Specific Differential Phase", 163, "°/km", ("N0K", "N1K", "N2K", "N3K"),
                ("163k0", "163k1", "163k2", "163k3"), 250.0, KDP_STOPS,
                legend=(0, 0.5, 1, 2, 3, 5, 7), decimals=2, short="KDP"),
    )
}
DEFAULT = "ref"
FALLBACK_CODES = {94: "ref", 99: "vel", 180: "ref", 182: "vel"}  # tgftp's standard-resolution siblings; TDWR's


def get(key: str) -> Product:
    return PRODUCTS.get(key, PRODUCTS[DEFAULT])


def for_site(site: Site | None) -> list[Product]:
    """The products a site makes, in menu order."""
    return [p for p in PRODUCTS.values() if p.available(site)]


def pick(key: str, site: Site | None) -> Product:
    """The product to show at a site: `key`, or reflectivity where the site doesn't make it.

    The setting itself is left alone, so going back to a WSR-88D brings back its CC, say.
    """
    p = get(key)
    return p if p.available(site) else PRODUCTS[DEFAULT]


def palette(product: Product, values: np.ndarray, rf_level: int | None) -> np.ndarray:
    """A (256, 4) uint8 RGBA table for a scan's data levels. No data is transparent."""
    out = np.zeros((256, 4), np.uint8)
    for i, v in enumerate(values[:256]):
        c = product.color(float(v))
        if c is not None:
            out[i] = (*c, 255)
    if product.shows_rf and rf_level is not None:
        out[rf_level] = (*RF_COLOR, 255)
    return out


def display(product: Product, value: float, units: str = "imperial") -> tuple[float, str]:
    """A decoded value in the units people read it in (knots for velocity in imperial)."""
    if product.units == "m/s" and units != "metric":
        return value * MS_TO_KT, "kt"
    return value, product.units


def label(product: Product, value: float, units: str = "imperial") -> str:
    """A legend label: signed whole numbers for velocity, plain numbers otherwise."""
    shown, _ = display(product, value, units)
    if product.units == "m/s":
        return f"{shown:+.0f}" if value else "0"
    return f"{shown:g}"


def fmt(product: Product, value: float, units: str = "imperial") -> str:
    """A sampled value with its units: "42.5 dBZ", "-23.4 kt", "0.97", "1.5 dB"."""
    shown, unit = display(product, value, units)
    return f"{shown:.{product.decimals}f} {unit}".rstrip()


def for_code(code: int) -> Product | None:
    if code in FALLBACK_CODES:
        return PRODUCTS[FALLBACK_CODES[code]]
    return next((p for p in PRODUCTS.values() if p.code == code), None)
