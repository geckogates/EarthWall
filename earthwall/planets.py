"""
Approximate positions of solar system bodies as seen from Earth right
now, for the "View from..." center modes: which point on Earth's surface
currently faces that body (the sub-point - the same idea as
sun.subsolar_point/moon.sublunar_point, generalized) and how far away it
currently is, so the globe's perspective view distance
(projections.Globe/render_image's globe_view_distance_km) can track a
real, moving target instead of a fixed preset.

Planetary positions use the standard low-precision Keplerian orbital
elements (Standish/JPL "Keplerian Elements for Approximate Positions of
the Major Planets", valid ~1800-2050) propagated as simple two-body
Kepler orbits. Same spirit as sun.py/moon.py: accurate to a small
fraction of a degree and a fraction of a percent in distance - plenty for
a wallpaper viewpoint, not for navigation.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone

from .moon import sublunar_point
from .sun import subsolar_point

AU_KM = 149597870.7
EARTH_RADIUS_KM = 6371.0

# body -> ((a, a/century), (e, e/century), (I deg, I/century),
#          (L deg, L/century), (long.peri deg, .../century),
#          (long.node deg, .../century)) at J2000.0.
_ELEMENTS = {
    "mercury": ((0.38709927, 0.00000037), (0.20563593, 0.00001906),
                (7.00497902, -0.00594749), (252.25032350, 149472.67411175),
                (77.45779628, 0.16047689), (48.33076593, -0.12534081)),
    "venus": ((0.72333566, 0.00000390), (0.00677672, -0.00004107),
              (3.39467605, -0.00078890), (181.97909950, 58517.81538729),
              (131.60246718, 0.00268329), (76.67984255, -0.27769418)),
    "earth": ((1.00000261, 0.00000562), (0.01671123, -0.00004392),
              (-0.00001531, -0.01294668), (100.46457166, 35999.37244981),
              (102.93768193, 0.32327364), (0.0, 0.0)),
    "mars": ((1.52371034, 0.00001847), (0.09339410, 0.00007882),
             (1.84969142, -0.00813131), (-4.55343205, 19140.30268499),
             (-23.94362959, 0.44441088), (49.55953891, -0.29257343)),
    "jupiter": ((5.20288700, -0.00011607), (0.04838624, -0.00013253),
                (1.30439695, -0.00183714), (34.39644051, 3034.74612775),
                (14.72847983, 0.21252668), (100.47390909, 0.20469106)),
    "saturn": ((9.53667594, -0.00125060), (0.05386179, -0.00050991),
               (2.48599187, 0.00193609), (49.95424423, 1222.49362201),
               (92.59887831, -0.41897216), (113.66242448, -0.28867794)),
    "uranus": ((19.18916464, -0.00196176), (0.04725744, -0.00004397),
               (0.77263783, -0.00242939), (313.23810451, 428.48202785),
               (170.95427630, 0.40805281), (74.01692503, 0.04240589)),
    "neptune": ((30.06992276, 0.00026291), (0.00859048, 0.00005105),
                (1.77004347, 0.00035372), (-55.12002969, 218.45945325),
                (44.96476227, -0.32241464), (131.78422574, -0.00508664)),
}

# Display order/labels for the GUI's center-mode dropdown and CLI help.
BODIES = ["sun", "moon", "mercury", "venus", "mars", "jupiter", "saturn",
          "uranus", "neptune"]
DISPLAY_NAMES = {
    "sun": "the Sun", "moon": "the Moon", "mercury": "Mercury",
    "venus": "Venus", "mars": "Mars", "jupiter": "Jupiter",
    "saturn": "Saturn", "uranus": "Uranus", "neptune": "Neptune",
}


def _julian_centuries(when_utc: datetime) -> float:
    jd = ((when_utc - datetime(2000, 1, 1, 12, tzinfo=timezone.utc))
          .total_seconds() / 86400.0 + 2451545.0)
    return (jd - 2451545.0) / 36525.0


def _solve_kepler(m_rad: float, e: float) -> float:
    """Eccentric anomaly via Newton's method - converges in a handful of
    iterations at these (all < 0.21) eccentricities."""
    E = m_rad
    for _ in range(8):
        E -= (E - e * math.sin(E) - m_rad) / (1 - e * math.cos(E))
    return E


def _heliocentric(body: str, T: float) -> tuple[float, float, float]:
    """Heliocentric ecliptic J2000 rectangular coordinates (AU) of `body`
    (a key of _ELEMENTS) at `T` Julian centuries from J2000.0."""
    (a0, ad), (e0, ed), (i0, idd), (l0, ld), (p0, pd), (n0, nd) = _ELEMENTS[body]
    a = a0 + ad * T
    e = e0 + ed * T
    inc = math.radians(i0 + idd * T)
    L = l0 + ld * T
    peri = p0 + pd * T
    node = n0 + nd * T
    M = math.radians(((L - peri) + 180) % 360 - 180)
    w = math.radians(((peri - node) + 180) % 360 - 180)
    om = math.radians(node % 360.0)

    E = _solve_kepler(M, e)
    xp = a * (math.cos(E) - e)
    yp = a * math.sqrt(max(0.0, 1 - e * e)) * math.sin(E)

    cw, sw = math.cos(w), math.sin(w)
    co, so = math.cos(om), math.sin(om)
    ci, si = math.cos(inc), math.sin(inc)

    x = (cw * co - sw * so * ci) * xp + (-sw * co - cw * so * ci) * yp
    y = (cw * so + sw * co * ci) * xp + (-sw * so + cw * co * ci) * yp
    z = (sw * si) * xp + (cw * si) * yp
    return x, y, z


def viewpoint(body: str, when: datetime | None = None) -> tuple[float, float, float]:
    """Return (latitude, longitude, distance_km) for `body` (a key of
    BODIES): the point on Earth's surface currently facing it (its
    "sub-point"), and its current center-to-surface distance, ready to
    feed straight into render_image's globe_view_distance_km.

    `when` must be timezone-aware; if omitted, uses the current UTC time.
    """
    if when is None:
        when = datetime.now(timezone.utc)
    elif when.tzinfo is None:
        raise ValueError("viewpoint requires a timezone-aware datetime")
    when_utc = when.astimezone(timezone.utc)
    T = _julian_centuries(when_utc)

    if body == "moon":
        lat, lon = sublunar_point(when_utc)
        # The Moon's actual orbit is far too perturbed for a clean
        # Keplerian ellipse to nail exactly, but its dominant term (this
        # two-body approximation, e=0.0549, a=384400 km) reproduces the
        # real ~356500-406700 km perigee-apogee range and the right phase.
        Mp = math.radians((134.9633964 + 477198.8675055 * T) % 360.0)
        e = 0.0549
        E = _solve_kepler(Mp, e)
        dist_km = 384400.0 * (1 - e * math.cos(E))
        return lat, lon, max(0.0, dist_km - EARTH_RADIUS_KM)

    ex, ey, ez = _heliocentric("earth", T)

    if body == "sun":
        lat, lon = subsolar_point(when_utc)
        dist_km = math.sqrt(ex * ex + ey * ey + ez * ez) * AU_KM
        return lat, lon, max(0.0, dist_km - EARTH_RADIUS_KM)

    px, py, pz = _heliocentric(body, T)
    gx, gy, gz = px - ex, py - ey, pz - ez

    dist_au = math.sqrt(gx * gx + gy * gy + gz * gz)
    lam = math.atan2(gy, gx)
    beta = math.atan2(gz, math.hypot(gx, gy))

    eps = math.radians(23.4393 - 0.0000004 * T)
    ra = math.atan2(math.sin(lam) * math.cos(eps) - math.tan(beta) * math.sin(eps),
                    math.cos(lam))
    dec = math.asin(math.sin(beta) * math.cos(eps)
                    + math.cos(beta) * math.sin(eps) * math.sin(lam))

    jd = ((when_utc - datetime(2000, 1, 1, 12, tzinfo=timezone.utc))
          .total_seconds() / 86400.0 + 2451545.0)
    gmst = (280.46061837 + 360.98564736629 * (jd - 2451545.0)
            + 0.000387933 * T * T - (T ** 3) / 38710000.0) % 360.0

    sub_lon = ((math.degrees(ra) - gmst + 180) % 360) - 180
    sub_lat = math.degrees(dec)
    return sub_lat, sub_lon, max(0.0, dist_au * AU_KM - EARTH_RADIUS_KM)
