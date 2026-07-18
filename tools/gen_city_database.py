"""Regenerate assets/city_database.json from the GeoNames cities5000
dataset (https://www.geonames.org/, CC BY 4.0).

Keeps cities with population >= 50k, plus every national capital (PPLC)
and first-order admin-division capital (PPLA - US/Australian states,
Canadian provinces, German Lander, Chinese provinces, ...) regardless of
size, sorted by population descending so search results surface major
cities first. Run from the repo root with the venv active:

    python tools/gen_city_database.py
"""
import io
import json
import zipfile
from pathlib import Path

import requests

UA = {"User-Agent": "Mozilla/5.0 (EarthWall map data fetch)"}
OUT = Path(__file__).resolve().parent.parent / "assets" / "city_database.json"
MIN_POPULATION = 50_000
ALWAYS_KEEP_FEATURE_CODES = {"PPLC", "PPLA"}

print("downloading countryInfo.txt ...")
r = requests.get("https://download.geonames.org/export/dump/countryInfo.txt",
                 headers=UA, timeout=120)
r.raise_for_status()
country_name = {}
for line in r.text.splitlines():
    if line.startswith("#") or not line.strip():
        continue
    cols = line.split("\t")
    if len(cols) > 4:
        country_name[cols[0]] = cols[4]

print("downloading cities5000.zip ...")
r = requests.get("https://download.geonames.org/export/dump/cities5000.zip",
                 headers=UA, timeout=300)
r.raise_for_status()
zf = zipfile.ZipFile(io.BytesIO(r.content))
data = zf.read("cities5000.txt").decode("utf-8")

rows = []
for line in data.splitlines():
    c = line.split("\t")
    # 2=asciiname 4=lat 5=lon 7=feature code 8=country code 14=population 17=timezone
    try:
        pop = int(c[14])
    except (ValueError, IndexError):
        continue
    # Keep cities at or above the population floor, plus national capitals
    # and state/province capitals of any size so every country's capital
    # (Reykjavik, Bern, Nuuk, Vaduz, Male, Apia, ...) and major admin
    # capitals are always searchable even if small.
    if pop < MIN_POPULATION and c[7] not in ALWAYS_KEEP_FEATURE_CODES:
        continue
    name = c[2].strip()
    country = country_name.get(c[8], c[8])
    tz = c[17].strip()
    if not name or not tz:
        continue
    rows.append((pop, name, country, round(float(c[4]), 2), round(float(c[5]), 2), tz))

rows.sort(key=lambda r: -r[0])

# Dedupe identical (name, country) keeping the most populous.
seen = set()
out = []
for pop, name, country, lat, lon, tz in rows:
    key = (name.lower(), country)
    if key in seen:
        continue
    seen.add(key)
    out.append([name, country, lat, lon, tz])

OUT.write_text(json.dumps(out, ensure_ascii=True, separators=(",", ":")),
               encoding="utf-8")
print(f"wrote {len(out)} cities -> {OUT} ({OUT.stat().st_size // 1024} KB)")
