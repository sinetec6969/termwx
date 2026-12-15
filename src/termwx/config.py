"""User settings stored in ~/.config/termwx/config.toml."""

from __future__ import annotations

import json
import math
import os
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .api.sats import MAX_HOURS, MIN_HOURS
from .drone import DroneLimits
from .models import Location
from .overlays import DEFAULT_LAYERS
from .units import IMPERIAL, METRIC


def default_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return Path(base) / "termwx" / "config.toml"


@dataclass
class SatSettings:
    """The [sats] table: the FM/APRS satellite tracker."""

    panel: bool = True
    tle_refresh_hours: float = 3.0
    min_elevation: float = 10.0
    # only these satellites (names, OSCAR numbers or NORAD numbers); empty = every FM/APRS satellite
    track: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> SatSettings:
        out = cls()
        if isinstance(d.get("panel"), bool):
            out.panel = d["panel"]
        for key in ("tle_refresh_hours", "min_elevation"):
            v = d.get(key)
            if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
                setattr(out, key, float(v))
        track = d.get("track")
        if isinstance(track, list):
            items = (str(t).strip() for t in track if isinstance(t, (str, int)) and not isinstance(t, bool))
            out.track = [t for t in items if t]
        return out.clamped()

    def clamped(self) -> SatSettings:
        self.tle_refresh_hours = max(MIN_HOURS, min(MAX_HOURS, self.tle_refresh_hours))
        self.min_elevation = max(0.0, min(80.0, self.min_elevation))
        return self


RADAR_GRAPHICS = ("auto", "off")
RADAR_BASEMAPS = ("outlines", "streets")


@dataclass
class PlacefileSetting:
    """One [[radar.placefiles]] entry: a GRLevelX placefile drawn on the radar."""

    url: str
    enabled: bool = True


def placefile_url_ok(url) -> bool:
    return (isinstance(url, str) and url.startswith(("http://", "https://")) and len(url) <= 1000
            and "://" in url and bool(url.split("://", 1)[1].split("/", 1)[0]) and not any(c.isspace() for c in url))


MAX_PLACEFILES = 16


@dataclass
class RadarSettings:
    """The [radar] table: the radar page (m)."""

    graphics: str = "auto"  # "auto": kitty/sixel images when the terminal supports them; "off": half-blocks
    span_mi: float = 150.0  # width of the view, remembered when zooming
    counties: bool = True
    site: str = "auto"  # a NEXRAD site id like "KGSP", or "auto" for the one nearest your location
    product: str = "ref"  # nexrad.products key: "ref", "vel", …
    tilt: int = 0  # 0 = lowest elevation
    basemap: str = "outlines"  # web map only: "outlines" (bundled) or "streets" (OpenFreeMap tiles)
    markers: bool = True  # the radar's storm tracks, hail, mesocyclones and TVS (t toggles)
    layers: list[str] = field(default_factory=lambda: list(DEFAULT_LAYERS))  # overlays shown (o toggles)
    placefiles: list[PlacefileSetting] = field(default_factory=list)  # [[radar.placefiles]]

    def to_dict(self) -> dict:
        """The plain [radar] keys (placefiles are written as their own tables)."""
        d = asdict(self)
        d.pop("placefiles")
        return d

    @classmethod
    def from_dict(cls, d: dict) -> RadarSettings:
        out = cls()
        if d.get("graphics") in RADAR_GRAPHICS:
            out.graphics = d["graphics"]
        v = d.get("span_mi")
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
            out.span_mi = max(10.0, min(1500.0, float(v)))
        if isinstance(d.get("counties"), bool):
            out.counties = d["counties"]
        if isinstance(d.get("markers"), bool):
            out.markers = d["markers"]
        if isinstance(d.get("layers"), list):
            out.layers = [x for x in DEFAULT_LAYERS if x in d["layers"]]
        out.placefiles = parse_placefiles(d.get("placefiles"))
        site = d.get("site")
        if isinstance(site, str) and (site.lower() == "auto" or (site.isalnum() and 3 <= len(site) <= 4)):
            out.site = "auto" if site.lower() == "auto" else site.upper()
        if isinstance(d.get("product"), str) and d["product"].isalnum():
            out.product = d["product"].lower()
        if d.get("basemap") in RADAR_BASEMAPS:
            out.basemap = d["basemap"]
        tilt = d.get("tilt")
        if isinstance(tilt, int) and not isinstance(tilt, bool):
            out.tilt = max(0, min(3, tilt))
        return out


@dataclass
class Config:
    units: str = IMPERIAL
    location: Location | None = None
    favorites: list[Location] = field(default_factory=list)
    desktop_notify: bool = True
    bell: bool = True
    animate: bool = True
    visitor: bool = True
    nearby_mi: float = 25.0  # also alert for storm warnings this close, or in your county (0: only over you)
    aviation_station: str = ""  # explicit ICAO override; empty = nearest METAR station
    drone: DroneLimits = field(default_factory=DroneLimits)
    sats: SatSettings = field(default_factory=SatSettings)
    radar: RadarSettings = field(default_factory=RadarSettings)
    path: Path = field(default_factory=default_path)

    @classmethod
    def load(cls, path: Path | None = None) -> Config:
        path = path or default_path()
        cfg = cls(path=path)
        try:
            data = tomllib.loads(path.read_text())
        except (OSError, tomllib.TOMLDecodeError):
            return cfg
        if data.get("units") in (IMPERIAL, METRIC):
            cfg.units = data["units"]
        for key in ("desktop_notify", "bell", "animate", "visitor"):
            if isinstance(data.get(key), bool):
                setattr(cfg, key, data[key])
        v = data.get("nearby_mi")
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
            cfg.nearby_mi = max(0.0, min(100.0, float(v)))
        if isinstance(data.get("aviation_station"), str):
            cfg.aviation_station = data["aviation_station"].strip().upper()
        if isinstance(data.get("drone"), dict):
            cfg.drone = DroneLimits.from_dict(data["drone"])
        if isinstance(data.get("sats"), dict):
            cfg.sats = SatSettings.from_dict(data["sats"])
        if isinstance(data.get("radar"), dict):
            cfg.radar = RadarSettings.from_dict(data["radar"])
        try:
            if "location" in data:
                cfg.location = Location.from_dict(data["location"])
            cfg.favorites = [Location.from_dict(f) for f in data.get("favorites", [])]
        except (KeyError, TypeError, ValueError):
            pass
        return cfg

    def save(self) -> None:
        lines = [
            "# termwx settings",
            f"units = {_q(self.units)}",
            f"desktop_notify = {_b(self.desktop_notify)}",
            f"bell = {_b(self.bell)}",
            f"animate = {_b(self.animate)}",
            f"visitor = {_b(self.visitor)}",
            f"nearby_mi = {_v(float(self.nearby_mi))}",
        ]
        if self.aviation_station:
            lines.append(f"aviation_station = {_q(self.aviation_station)}")
        lines.append("")
        lines += ["[drone]", *(f"{k} = {_v(v)}" for k, v in self.drone.to_dict().items()), ""]
        lines += ["[sats]", *(f"{k} = {_v(v)}" for k, v in self.sats.to_dict().items()), ""]
        lines += ["[radar]", *(f"{k} = {_v(v)}" for k, v in self.radar.to_dict().items()), ""]
        for pf in self.radar.placefiles:
            lines += ["[[radar.placefiles]]", f"url = {_q(pf.url)}", f"enabled = {_b(pf.enabled)}", ""]
        if self.location:
            lines += ["[location]", *_table(self.location), ""]
        for fav in self.favorites:
            lines += ["[[favorites]]", *_table(fav), ""]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text("\n".join(lines))
        tmp.replace(self.path)

    def is_favorite(self, loc: Location) -> bool:
        return any(loc.same_place(f) for f in self.favorites)

    def toggle_favorite(self, loc: Location) -> bool:
        """Add or remove; returns True if it is now a favorite."""
        if self.is_favorite(loc):
            self.favorites = [f for f in self.favorites if not loc.same_place(f)]
            return False
        self.favorites.append(loc)
        return True


def parse_placefiles(items) -> list[PlacefileSetting]:
    """[{url, enabled}, …] from TOML or a phone, keeping the valid, distinct ones."""
    out: list[PlacefileSetting] = []
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict) or not placefile_url_ok(it.get("url")):
            continue
        if any(p.url == it["url"] for p in out) or len(out) >= MAX_PLACEFILES:
            continue
        out.append(PlacefileSetting(it["url"], it.get("enabled") is not False))
    return out


def _q(s: str) -> str:
    # JSON string escapes are valid TOML basic-string escapes.
    return json.dumps(s, ensure_ascii=False)


def _b(v: bool) -> str:
    return "true" if v else "false"


def _v(v) -> str:
    if isinstance(v, list):
        return "[" + ", ".join(_v(x) for x in v) + "]"
    if isinstance(v, str):
        return _q(v)
    return _b(v) if isinstance(v, bool) else f"{v:g}" if isinstance(v, float) else str(v)


def _table(loc: Location) -> list[str]:
    out = []
    for k, v in loc.to_dict().items():
        out.append(f"{k} = {v!r}" if isinstance(v, float) else f"{k} = {_q(str(v))}")
    return out
