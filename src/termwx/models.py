"""Plain data containers shared by the API layer and the UI."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime


US_STATE_ABBR = {
    "Alabama": "AL", "Alaska": "AK", "Arizona": "AZ", "Arkansas": "AR", "California": "CA", "Colorado": "CO",
    "Connecticut": "CT", "Delaware": "DE", "Florida": "FL", "Georgia": "GA", "Hawaii": "HI", "Idaho": "ID",
    "Illinois": "IL", "Indiana": "IN", "Iowa": "IA", "Kansas": "KS", "Kentucky": "KY", "Louisiana": "LA",
    "Maine": "ME", "Maryland": "MD", "Massachusetts": "MA", "Michigan": "MI", "Minnesota": "MN",
    "Mississippi": "MS", "Missouri": "MO", "Montana": "MT", "Nebraska": "NE", "Nevada": "NV",
    "New Hampshire": "NH", "New Jersey": "NJ", "New Mexico": "NM", "New York": "NY", "North Carolina": "NC",
    "North Dakota": "ND", "Ohio": "OH", "Oklahoma": "OK", "Oregon": "OR", "Pennsylvania": "PA",
    "Rhode Island": "RI", "South Carolina": "SC", "South Dakota": "SD", "Tennessee": "TN", "Texas": "TX",
    "Utah": "UT", "Vermont": "VT", "Virginia": "VA", "Washington": "WA", "West Virginia": "WV",
    "Wisconsin": "WI", "Wyoming": "WY", "District of Columbia": "DC",
}


@dataclass
class Location:
    name: str
    lat: float
    lon: float
    region: str = ""
    country: str = ""
    country_code: str = ""
    timezone: str = ""

    @property
    def label(self) -> str:
        parts = [self.name]
        if self.region and self.region != self.name:
            parts.append(US_STATE_ABBR.get(self.region, self.region) if self.country_code == "US" else self.region)
        if self.country_code and self.country_code != "US":
            parts.append(self.country_code)
        return ", ".join(parts)

    @property
    def coords(self) -> str:
        ns = "N" if self.lat >= 0 else "S"
        ew = "E" if self.lon >= 0 else "W"
        return f"{abs(self.lat):.2f}°{ns} {abs(self.lon):.2f}°{ew}"

    def same_place(self, other: Location | None) -> bool:
        return other is not None and abs(self.lat - other.lat) < 0.01 and abs(self.lon - other.lon) < 0.01

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "lat": self.lat,
            "lon": self.lon,
            "region": self.region,
            "country": self.country,
            "country_code": self.country_code,
            "timezone": self.timezone,
        }

    @classmethod
    def from_dict(cls, d: dict) -> Location:
        return cls(
            name=str(d.get("name", "")),
            lat=float(d["lat"]),
            lon=float(d["lon"]),
            region=str(d.get("region", "")),
            country=str(d.get("country", "")),
            country_code=str(d.get("country_code", "")),
            timezone=str(d.get("timezone", "")),
        )


@dataclass
class Current:
    time: datetime
    temp: float
    feels_like: float
    humidity: float
    dew_point: float
    code: int
    is_day: bool
    wind_speed: float
    wind_dir: float
    wind_gust: float
    pressure: float  # always hPa from the API
    cloud_cover: float
    precip: float
    visibility: float  # always meters from the API
    uv: float


@dataclass
class Hour:
    time: datetime
    temp: float
    precip_prob: float
    code: int
    pressure: float
    # Drone checks; None when the forecast didn't include them.
    wind_speed: float | None = None
    wind_gust: float | None = None
    wind_dir: float | None = None
    wind_120m: float | None = None  # ≈ 400 ft AGL
    visibility: float | None = None  # meters
    precip: float | None = None


@dataclass
class Day:
    date: date
    code: int
    temp_max: float
    temp_min: float
    precip_prob: float
    precip_sum: float
    wind_max: float
    sunrise: datetime | None
    sunset: datetime | None
    uv_max: float


@dataclass
class Weather:
    location: Location
    units: str
    current: Current
    hours: list[Hour]
    days: list[Day]
    aqi: int | None = None
    timezone_abbr: str = ""
    fetched_at: datetime = field(default_factory=datetime.now)
    stale: bool = False

    @property
    def today(self) -> Day | None:
        return self.days[0] if self.days else None

    @property
    def pressure_forecast_change(self) -> float:
        """Forecast hPa change over the next 3 hours (positive = rising).

        This is model output, not a measured 3-hour pressure tendency.
        """
        if len(self.hours) < 4:
            return 0.0
        return self.hours[3].pressure - self.hours[0].pressure


SEVERITY_RANK = {"Extreme": 4, "Severe": 3, "Moderate": 2, "Minor": 1, "Unknown": 0}


@dataclass
class Alert:
    id: str
    event: str
    severity: str
    headline: str
    description: str = ""
    instruction: str = ""
    urgency: str = ""
    certainty: str = ""
    area: str = ""
    sender: str = ""
    onset: datetime | None = None
    ends: datetime | None = None
    expires: datetime | None = None
    source: str = "NWS"
    polygons: list[list[tuple[float, float]]] = field(default_factory=list)  # (lat, lon) rings, storm-based warnings
    counties: list[int] = field(default_factory=list)  # county FIPS codes (from SAME), e.g. 37119
    vtec: str = ""  # the first P-VTEC string, e.g. "/O.NEW.KGSP.TO.W.0012.261210T2235Z-261210T2315Z/"
    detection: str = ""  # tornadoDetection: "RADAR INDICATED", "OBSERVED"…
    damage: str = ""  # tornado/thunderstorm/flash flood damage threat: "CONSIDERABLE", "CATASTROPHIC"…
    message_type: str = ""  # Alert, Update, Cancel
    # A warning near you rather than over you (nearby.py): how far to its polygon and which way.
    distance_km: float | None = None
    bearing: float | None = None
    in_county: bool = False

    @property
    def rank(self) -> int:
        return SEVERITY_RANK.get(self.severity, 0)

    @property
    def is_nearby(self) -> bool:
        """Near you but not over your point (from the area query, not the point query)."""
        return self.in_county or (self.distance_km is not None and self.distance_km > 0)


@dataclass
class AlertsResult:
    alerts: list[Alert]
    supported: bool = True
    stale: bool = False
    error: str = ""
    fetched_at: datetime = field(default_factory=datetime.now)


@dataclass
class KpPoint:
    time: datetime
    kp: float
    kind: str  # observed | estimated | predicted


@dataclass
class ScaleOutlook:
    date: date
    g: int | None
    r_minor_prob: int | None
    r_major_prob: int | None
    s_prob: int | None


@dataclass
class SwpcMessage:
    product_id: str
    issued: datetime
    code: str
    title: str
    body: str
    scale: str = ""  # e.g. "G3" when the message carries a NOAA scale

    @property
    def level(self) -> int:
        return int(self.scale[1:]) if len(self.scale) == 2 and self.scale[1].isdigit() else 0


@dataclass
class HfConditions:
    """HF propagation at the user's location (see termwx.hf)."""

    muf: float | None = None  # MUF(3000)F2, MHz
    fof2: float | None = None  # F2 critical frequency (NVIS ceiling), MHz
    station: str = ""  # nearest ionosonde used
    station_km: float | None = None
    station_time: datetime | None = None
    station_count: int = 0
    nearest_station_km: float | None = None  # nearest recent ionosonde, even if out of range
    luf: float | None = None  # estimated, MHz
    luf_source: str = ""  # "" (quiet-day model), "SWF", "PCA" or "D-RAP" when absorption events dominate
    haf: float | None = None  # D-RAP highest frequency affected by 1 dB absorption, MHz
    swf: bool = False
    pca: bool = False


@dataclass
class SpaceWeather:
    g_now: int = 0
    s_now: int = 0
    r_now: int = 0
    outlook: list[ScaleOutlook] = field(default_factory=list)
    kp: list[KpPoint] = field(default_factory=list)
    wind_speed: float | None = None
    wind_density: float | None = None
    bt: float | None = None
    bz: float | None = None
    bz_history: list[float] = field(default_factory=list)
    speed_history: list[float] = field(default_factory=list)
    flare_current: str = ""
    flare_max: str = ""
    flare_max_time: datetime | None = None
    f107: float | None = None
    messages: list[SwpcMessage] = field(default_factory=list)
    aurora_overhead: int | None = None
    aurora_nearby: int | None = None
    aurora_time: datetime | None = None
    hf: HfConditions | None = None
    errors: list[str] = field(default_factory=list)
    fetched_at: datetime = field(default_factory=datetime.now)
    stale: bool = False

    @property
    def kp_now(self) -> KpPoint | None:
        now = datetime.now().astimezone()
        past = [p for p in self.kp if p.time <= now]
        return past[-1] if past else (self.kp[0] if self.kp else None)

    @property
    def kp_max_forecast(self) -> KpPoint | None:
        future = [p for p in self.kp if p.kind == "predicted"]
        return max(future, key=lambda p: p.kp) if future else None


@dataclass
class Quip:
    """Something for the sky visitor's sign: a quote, fact, joke, headline…"""

    kind: str  # header on the sign, e.g. "fun fact"
    text: str
    reveal: str = ""  # punchline or answer, shown after a pause
    credit: str = ""  # author or source


@dataclass
class DiscussionSection:
    title: str  # e.g. "AVIATION /18Z TUESDAY THROUGH SATURDAY/"
    body: str

    @property
    def key(self) -> str:
        """Leading words of the title, e.g. "AVIATION", "NEAR TERM", "LONG TERM"."""
        return self.title.split("/", 1)[0].split("...", 1)[0].strip().upper()


@dataclass
class ForecastDiscussion:
    """An NWS Area Forecast Discussion, kept verbatim."""

    office: str  # WFO identifier, e.g. "GSP"
    issued: datetime
    text: str
    product_id: str = ""
    sections: list[DiscussionSection] = field(default_factory=list)
    fetched_at: datetime = field(default_factory=datetime.now)
    stale: bool = False

    @property
    def aviation(self) -> DiscussionSection | None:
        return next((s for s in self.sections if s.key.startswith("AVIATION")), None)
