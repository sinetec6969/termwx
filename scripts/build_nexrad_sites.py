"""Regenerate src/termwx/data/nexrad_sites.json from NCEI's NEXRAD station list.

    python scripts/build_nexrad_sites.py [path/to/nexrad-stations.txt]

Without a path it downloads https://www.ncei.noaa.gov/access/homr/file/nexrad-stations.txt.
WSR-88D sites (STNTYPE "NEXRAD") and the FAA's Terminal Doppler Weather Radars
(STNTYPE "TDWR", marked "kind": "tdwr") are kept.
"""

from __future__ import annotations

import json
import sys
import urllib.request
from pathlib import Path

URL = "https://www.ncei.noaa.gov/access/homr/file/nexrad-stations.txt"
OUT = Path(__file__).resolve().parent.parent / "src" / "termwx" / "data" / "nexrad_sites.json"


FIXES = {"Afb": "AFB", "Jfk": "JFK", "Wfo": "WFO", "Ohare": "O'Hare", "Airpor": "Airport"}  # after .title()


def name(raw: str) -> str:
    return " ".join(FIXES.get(w, w) for w in raw.title().split())


def parse(text: str) -> list[dict]:
    lines = text.splitlines()
    head, rule = lines[0], lines[1]
    # Column spans come from the dashed rule under the header.
    spans, start = [], None
    for i, ch in enumerate(rule + " "):
        if ch == "-" and start is None:
            start = i
        elif ch != "-" and start is not None:
            spans.append((start, i))
            start = None
    names = [head[a:b].strip() for a, b in spans]
    sites = []
    for line in lines[2:]:
        row = {n: line[a:b].strip() for n, (a, b) in zip(names, spans)}
        kind = row.get("STNTYPE")
        if kind not in ("NEXRAD", "TDWR") or not row.get("ICAO"):
            continue
        site = {
            "id": row["ICAO"],
            "name": name(row["NAME"]),
            "st": row["ST"],
            "lat": round(float(row["LAT"]), 4),
            "lon": round(float(row["LON"]), 4),
            "elev_ft": int(float(row["ELEV"] or 0)),
        }
        if kind == "TDWR":
            site["kind"] = "tdwr"
        sites.append(site)
    return sorted(sites, key=lambda s: s["id"])


def main() -> None:
    if len(sys.argv) > 1:
        text = Path(sys.argv[1]).read_text()
    else:
        with urllib.request.urlopen(URL, timeout=60) as r:
            text = r.read().decode()
    sites = parse(text)
    OUT.write_text(json.dumps(sites, separators=(",", ":")) + "\n")
    print(f"wrote {len(sites)} sites to {OUT}")


if __name__ == "__main__":
    main()
