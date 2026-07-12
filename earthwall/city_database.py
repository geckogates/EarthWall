"""
A searchable list of ~14,000 world cities (population 50,000+, plus every
national and first-order admin-division capital regardless of size) for
the GUI's "add city" picker, so users can search by name instead of
hunting down coordinates and IANA timezone names themselves. Not
exhaustive - if someone's city isn't listed, the GUI also supports fully
manual entry (name/lat/lon/timezone).

The data lives in assets/city_database.json, generated from the GeoNames
cities5000 dataset (https://www.geonames.org/, CC BY 4.0) by
tools/gen_city_database.py: ASCII city name, country name, coordinates,
and IANA timezone, ordered by population descending so searches surface
the biggest match first.

Format of each entry: (name, country, lat, lon, tz)
"""
from __future__ import annotations

import json
from pathlib import Path

_DB_PATH = Path(__file__).resolve().parent.parent / "assets" / "city_database.json"


def _load_database() -> list[tuple]:
    try:
        with open(_DB_PATH, encoding="utf-8") as f:
            return [tuple(row) for row in json.load(f)]
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        # Missing or corrupt data file: the search box just returns no
        # results, and manual entry in the city dialog still works.
        return []


CITY_DATABASE = _load_database()


def search_cities(query: str, limit: int = 20) -> list[tuple]:
    """Case-insensitive search over city and country names. Name-prefix
    matches rank first; within each group the database's population
    ordering is preserved, so big cities surface before small ones."""
    q = query.strip().lower()
    if not q:
        return CITY_DATABASE[:limit]
    prefix, substring = [], []
    for c in CITY_DATABASE:
        name = c[0].lower()
        if name.startswith(q):
            prefix.append(c)
        elif q in name or q in c[1].lower():
            substring.append(c)
        if len(prefix) >= limit:
            break
    return (prefix + substring)[:limit]
