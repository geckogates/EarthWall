"""
Moon phase calculation.

Uses the mean synodic month against a known new-moon epoch - the same
lightweight approximation EarthView-style tools use. True lunations vary
by up to ~7 hours from the mean, so this is accurate to well under a day,
which is plenty for a phase icon on a wallpaper.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone

SYNODIC_MONTH_DAYS = 29.530588853

# A well-documented new moon: 2000-01-06 18:14 UTC.
_REF_NEW_MOON = datetime(2000, 1, 6, 18, 14, tzinfo=timezone.utc)


def moon_phase(when: datetime | None = None) -> float:
    """Return the phase as a fraction of the synodic cycle in [0, 1):
    0 = new moon, 0.25 = first quarter (waxing), 0.5 = full,
    0.75 = last quarter (waning).

    `when` must be timezone-aware; if omitted, uses the current UTC time.
    """
    if when is None:
        when = datetime.now(timezone.utc)
    elif when.tzinfo is None:
        raise ValueError("moon_phase requires a timezone-aware datetime")
    days = (when - _REF_NEW_MOON).total_seconds() / 86400.0
    return (days / SYNODIC_MONTH_DAYS) % 1.0


def illuminated_fraction(phase: float) -> float:
    """Fraction of the disc that is lit, 0 (new) to 1 (full)."""
    return (1.0 - math.cos(2.0 * math.pi * phase)) / 2.0


def _norm_deg(deg: float) -> float:
    return deg % 360.0


def sublunar_point(when: datetime | None = None) -> tuple[float, float]:
    """Return (latitude, longitude) in degrees of the point on Earth where
    the Moon is directly overhead - the lunar analogue of
    `sun.subsolar_point`. Uses Meeus's truncated low-precision lunar
    position series (chapter 47 main terms only): accurate to a few
    arcminutes, which is plenty for a soft glow on a wallpaper.

    `when` must be timezone-aware; if omitted, uses the current UTC time.
    """
    if when is None:
        when = datetime.now(timezone.utc)
    elif when.tzinfo is None:
        raise ValueError("sublunar_point requires a timezone-aware datetime")
    when_utc = when.astimezone(timezone.utc)

    jd = (when_utc - datetime(2000, 1, 1, 12, tzinfo=timezone.utc)).total_seconds() \
        / 86400.0 + 2451545.0
    T = (jd - 2451545.0) / 36525.0

    Lp = _norm_deg(218.3164477 + 481267.88123421 * T)
    D = _norm_deg(297.8501921 + 445267.1114034 * T)
    M = _norm_deg(357.5291092 + 35999.0502909 * T)
    Mp = _norm_deg(134.9633964 + 477198.8675055 * T)
    F = _norm_deg(93.2720950 + 483202.0175233 * T)

    d, m, mp, f = map(math.radians, (D, M, Mp, F))

    lon = Lp + (
        6.289 * math.sin(mp)
        - 1.274 * math.sin(2 * d - mp)
        + 0.658 * math.sin(2 * d)
        - 0.186 * math.sin(m)
        - 0.059 * math.sin(2 * d - 2 * mp)
        - 0.057 * math.sin(2 * d - m - mp)
        + 0.053 * math.sin(2 * d + mp)
        + 0.046 * math.sin(2 * d - m)
        + 0.041 * math.sin(mp - m)
        - 0.035 * math.sin(d)
        - 0.031 * math.sin(mp + m)
    )
    lat = (
        5.128 * math.sin(f)
        + 0.281 * math.sin(mp + f)
        + 0.278 * math.sin(mp - f)
        + 0.173 * math.sin(2 * d - f)
    )

    lam, beta = math.radians(_norm_deg(lon)), math.radians(lat)
    eps = math.radians(23.4393 - 0.0000004 * T)

    ra = math.atan2(
        math.sin(lam) * math.cos(eps) - math.tan(beta) * math.sin(eps),
        math.cos(lam),
    )
    dec = math.asin(math.sin(beta) * math.cos(eps)
                    + math.cos(beta) * math.sin(eps) * math.sin(lam))

    gmst = _norm_deg(
        280.46061837 + 360.98564736629 * (jd - 2451545.0)
        + 0.000387933 * T * T - (T ** 3) / 38710000.0
    )

    sublunar_lon = math.degrees(ra) - gmst
    sublunar_lon = ((sublunar_lon + 180) % 360) - 180
    sublunar_lat = math.degrees(dec)

    return sublunar_lat, sublunar_lon
