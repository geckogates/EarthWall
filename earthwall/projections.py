"""
Map projections for the wallpaper renderer. The day/night compositing
always happens in equirectangular space; these projections then remap
that composite onto the output canvas by inverse mapping - for every
output pixel, compute which (lon, lat) it shows and sample the source.
Each projection also provides a forward transform so city markers can be
placed on the projected map (returning None for points that aren't
visible, e.g. the far hemisphere of the globe view).

All formulas are the standard spherical forms from Snyder, "Map
Projections: A Working Manual" (USGS PP 1395), with R=1 and longitudes
relative to the map's center meridian, in radians.
"""
from __future__ import annotations

import math
import random

import numpy as np
from PIL import Image

_EPS = 1e-9


class _Projection:
    """Base: subclasses define id, label, bounds (half-width/half-height of
    the symmetric projection plane), a vectorized inverse, and a scalar
    forward.

    `extend_mode`/`x_extent` describe how the projection continues past
    its own boundary, for the extend-to-fill-the-screen mode (the map
    keeps its normal scale and the world simply carries on - wrapping
    across the ±180° meridian, coming down the far side past a pole -
    until it reaches the monitor edge):

    - "fold": generic continuation. Horizontally the plane wraps with the
      valid region's local width at that height (`x_extent`), so the wrap
      seam is exactly the ±180° meridian and content is continuous across
      it. Vertically the plane reflects at the pole line with a 180°
      longitude shift - travelling up past the North Pole comes down the
      far side of the world.
    - "natural": the inverse formulas are already defined over the whole
      plane and ARE the projection's true continuation (Azimuthal
      Equidistant repeats the world in rings; Transverse Mercator extends
      to infinity), so just relax the valid mask.
    - "fold_x_only": wrap horizontally, but vertically the projection
      genuinely extends on its own (Mercator's poles are at infinity).
    - "none": no meaningful continuation exists (the orthographic globe -
      the rest of the sphere is behind the planet)."""
    id: str = ""
    label: str = ""
    half_w: float = math.pi
    half_h: float = math.pi / 2
    rect_plane: bool = False
    extend_mode: str = "fold"

    def x_extent(self, Y: np.ndarray) -> np.ndarray:
        """Local half-width of the valid region at plane height(s) Y
        (|Y| <= half_h) - the ±180° meridian's plane position. Default:
        rectangular region, constant width."""
        return np.full_like(Y, self.half_w)

    def inverse(self, X: np.ndarray, Y: np.ndarray):
        """(X, Y) projection-plane coords -> (lon, lat, valid) arrays."""
        raise NotImplementedError

    def forward(self, lon: float, lat: float):
        """(lon, lat) radians -> (x, y) plane coords, or None if hidden."""
        raise NotImplementedError


class Equirectangular(_Projection):
    id, label = "equirectangular", "Equirectangular"
    half_w, half_h = math.pi, math.pi / 2

    def inverse(self, X, Y):
        valid = (np.abs(X) <= math.pi + _EPS) & (np.abs(Y) <= math.pi / 2 + _EPS)
        return X, Y, valid

    def forward(self, lon, lat):
        return lon, lat


class Miller(_Projection):
    id, label = "miller", "Miller"
    half_w, half_h = math.pi, 1.25 * math.asinh(math.tan(0.8 * math.pi / 2))

    def inverse(self, X, Y):
        lat = np.arctan(np.sinh(Y / 1.25)) / 0.8
        valid = (np.abs(X) <= math.pi + _EPS) & (np.abs(Y) <= self.half_h + _EPS)
        return X, lat, valid

    def forward(self, lon, lat):
        return lon, 1.25 * math.asinh(math.tan(0.8 * lat))


class Mercator(_Projection):
    # Clipped at ~85.05° so the world is the classic square.
    id, label = "mercator", "Mercator"
    extend_mode = "fold_x_only"  # vertically the poles are at infinity
    half_w, half_h = math.pi, math.pi
    _MAX_LAT = math.radians(85.05113)

    def inverse(self, X, Y):
        lat = 2 * np.arctan(np.exp(Y)) - math.pi / 2
        valid = (np.abs(X) <= math.pi + _EPS) & (np.abs(Y) <= math.pi + _EPS)
        return X, lat, valid

    def forward(self, lon, lat):
        lat = max(-self._MAX_LAT, min(self._MAX_LAT, lat))
        return lon, math.asinh(math.tan(lat))


class TransverseMercator(_Projection):
    # The whole world in TM: y runs the full central meridian circle, x is
    # clamped (it diverges at the singular points 90°E/W on the equator).
    id, label = "transverse_mercator", "Transverse Mercator"
    extend_mode = "natural"  # the formulas cover the whole plane
    half_w, half_h = 1.5, math.pi

    def inverse(self, X, Y):
        lat = np.arcsin(np.clip(np.sin(Y) / np.cosh(X), -1, 1))
        lon = np.arctan2(np.sinh(X), np.cos(Y))
        valid = (np.abs(X) <= self.half_w + _EPS) & (np.abs(Y) <= math.pi + _EPS)
        return lon, lat, valid

    def forward(self, lon, lat):
        B = math.cos(lat) * math.sin(lon)
        if abs(B) >= math.tanh(self.half_w):
            return None  # beyond the clamped strip
        x = math.atanh(B)
        y = math.atan2(math.sin(lat), math.cos(lat) * math.cos(lon))
        return x, y


class Sinusoidal(_Projection):
    id, label = "sinusoidal", "Sinusoidal"
    half_w, half_h = math.pi, math.pi / 2

    def x_extent(self, Y):
        # boundary meridian: x = pi*cos(lat), and Y IS the latitude
        return np.maximum(math.pi * np.cos(Y), 1e-6)

    def inverse(self, X, Y):
        lat = Y
        cos_lat = np.cos(lat)
        with np.errstate(divide="ignore", invalid="ignore"):
            lon = np.where(cos_lat > _EPS, X / np.maximum(cos_lat, _EPS), 0.0)
        valid = (np.abs(lon) <= math.pi) & (np.abs(Y) <= math.pi / 2 + _EPS)
        return lon, lat, valid

    def forward(self, lon, lat):
        return lon * math.cos(lat), lat


class Mollweide(_Projection):
    id, label = "mollweide", "Mollweide"
    half_w, half_h = 2 * math.sqrt(2), math.sqrt(2)

    def x_extent(self, Y):
        # elliptical boundary
        return np.maximum(self.half_w * np.sqrt(np.clip(
            1.0 - (Y / self.half_h) ** 2, 0.0, 1.0)), 1e-6)

    def inverse(self, X, Y):
        valid = (X / self.half_w) ** 2 + (Y / self.half_h) ** 2 <= 1.0
        theta = np.arcsin(np.clip(Y / math.sqrt(2), -1, 1))
        lat = np.arcsin(np.clip((2 * theta + np.sin(2 * theta)) / math.pi, -1, 1))
        cos_theta = np.cos(theta)
        with np.errstate(divide="ignore", invalid="ignore"):
            lon = np.where(cos_theta > _EPS,
                           math.pi * X / (2 * math.sqrt(2) * np.maximum(cos_theta, _EPS)),
                           0.0)
        valid &= np.abs(lon) <= math.pi + _EPS
        return lon, lat, valid

    def forward(self, lon, lat):
        if abs(lat) > math.pi / 2 - 1e-6:
            theta = math.copysign(math.pi / 2, lat)
        else:
            theta = lat
            target = math.pi * math.sin(lat)
            for _ in range(12):
                f = 2 * theta + math.sin(2 * theta) - target
                theta -= f / (2 + 2 * math.cos(2 * theta))
        x = (2 * math.sqrt(2) / math.pi) * lon * math.cos(theta)
        y = math.sqrt(2) * math.sin(theta)
        return x, y


class Hammer(_Projection):
    id, label = "hammer", "Hammer"
    half_w, half_h = 2 * math.sqrt(2), math.sqrt(2)

    def x_extent(self, Y):
        # elliptical boundary
        return np.maximum(self.half_w * np.sqrt(np.clip(
            1.0 - (Y / self.half_h) ** 2, 0.0, 1.0)), 1e-6)

    def inverse(self, X, Y):
        valid = (X / self.half_w) ** 2 + (Y / self.half_h) ** 2 <= 1.0
        z2 = 1 - (X / 4) ** 2 - (Y / 2) ** 2
        z = np.sqrt(np.clip(z2, 0, None))
        lon = 2 * np.arctan2(z * X, 2 * (2 * z2 - 1))
        lat = np.arcsin(np.clip(z * Y, -1, 1))
        return lon, lat, valid

    def forward(self, lon, lat):
        d = math.sqrt(1 + math.cos(lat) * math.cos(lon / 2))
        x = 2 * math.sqrt(2) * math.cos(lat) * math.sin(lon / 2) / d
        y = math.sqrt(2) * math.sin(lat) / d
        return x, y


# Robinson's defining table: (latitude°, parallel length scale X, distance
# from equator scale Y). x = 0.8487*X*lon, y = 1.3523*Y.
_ROBINSON_LAT = np.arange(0, 95, 5, dtype=np.float64)
_ROBINSON_X = np.array([
    1.0000, 0.9986, 0.9954, 0.9900, 0.9822, 0.9730, 0.9600, 0.9427, 0.9216,
    0.8962, 0.8679, 0.8350, 0.7986, 0.7597, 0.7186, 0.6732, 0.6213, 0.5722,
    0.5322])
_ROBINSON_Y = np.array([
    0.0000, 0.0620, 0.1240, 0.1860, 0.2480, 0.3100, 0.3720, 0.4340, 0.4958,
    0.5571, 0.6176, 0.6769, 0.7346, 0.7903, 0.8435, 0.8936, 0.9394, 0.9761,
    1.0000])


class Robinson(_Projection):
    id, label = "robinson", "Robinson"
    half_w, half_h = 0.8487 * math.pi, 1.3523

    def x_extent(self, Y):
        lat_deg = np.interp(np.clip(np.abs(Y) / 1.3523, 0, 1),
                            _ROBINSON_Y, _ROBINSON_LAT)
        return np.maximum(
            0.8487 * math.pi * np.interp(lat_deg, _ROBINSON_LAT, _ROBINSON_X),
            1e-6)

    def inverse(self, X, Y):
        y_frac = np.clip(np.abs(Y) / 1.3523, 0, 1)
        lat_deg = np.interp(y_frac, _ROBINSON_Y, _ROBINSON_LAT)
        lat = np.radians(lat_deg) * np.sign(Y)
        x_scale = np.interp(lat_deg, _ROBINSON_LAT, _ROBINSON_X)
        lon = X / (0.8487 * x_scale)
        valid = (np.abs(lon) <= math.pi + _EPS) & (np.abs(Y) <= self.half_h + _EPS)
        return lon, lat, valid

    def forward(self, lon, lat):
        lat_deg = abs(math.degrees(lat))
        x_scale = float(np.interp(lat_deg, _ROBINSON_LAT, _ROBINSON_X))
        y_scale = float(np.interp(lat_deg, _ROBINSON_LAT, _ROBINSON_Y))
        return 0.8487 * x_scale * lon, 1.3523 * y_scale * math.copysign(1, lat)


class VanDerGrinten(_Projection):
    # Van der Grinten I: the whole world in a circle of radius pi.
    id, label = "vandergrinten", "Van der Grinten"
    half_w, half_h = math.pi, math.pi

    def x_extent(self, Y):
        # circular boundary of radius pi
        return np.maximum(np.sqrt(np.clip(math.pi ** 2 - Y * Y, 0.0, None)), 1e-6)

    def inverse(self, X, Y):
        X = X / math.pi
        Y = Y / math.pi
        r2 = X * X + Y * Y
        valid = r2 <= 1.0 + _EPS

        with np.errstate(divide="ignore", invalid="ignore"):
            # Longitude (Snyder 28-19); straightforward except at X=0.
            lon = np.where(
                np.abs(X) > _EPS,
                math.pi * (r2 - 1 + np.sqrt(1 + 2 * (X * X - Y * Y) + r2 * r2))
                / (2 * np.where(np.abs(X) > _EPS, X, 1.0)),
                0.0,
            )
            # Latitude (Snyder 28-14..18): the real root of a cubic.
            c1 = -np.abs(Y) * (1 + r2)
            c2 = c1 - 2 * Y * Y + X * X
            c3 = -2 * c1 + 1 + 2 * Y * Y + r2 * r2
            d = Y * Y / c3 + (2 * c2 ** 3 / c3 ** 3 - 9 * c1 * c2 / c3 ** 2) / 27
            a1 = (c1 - c2 * c2 / (3 * c3)) / c3
            m1 = 2 * np.sqrt(np.clip(-a1 / 3, 0, None))
            arg = np.clip(3 * d / (a1 * np.where(m1 > _EPS, m1, 1.0)), -1, 1)
            theta1 = np.arccos(arg) / 3
            lat = math.pi * (-m1 * np.cos(theta1 + math.pi / 3) - c2 / (3 * c3))
        lat = np.where(np.abs(Y) > _EPS, lat * np.sign(Y), 0.0)
        lat = np.nan_to_num(lat, nan=0.0)
        return lon, np.clip(lat, -math.pi / 2, math.pi / 2), valid

    def forward(self, lon, lat):
        if abs(lat) < 1e-8:
            return lon, 0.0
        theta = math.asin(min(1.0, abs(2 * lat / math.pi)))
        if abs(lon) < 1e-8 or abs(abs(lat) - math.pi / 2) < 1e-8:
            return 0.0, math.copysign(math.pi * math.tan(theta / 2), lat)
        A = 0.5 * abs(math.pi / lon - lon / math.pi)
        G = math.cos(theta) / (math.sin(theta) + math.cos(theta) - 1)
        P = G * (2 / math.sin(theta) - 1)
        Q = A * A + G
        P2A2 = P * P + A * A
        x = math.copysign(
            math.pi * (A * (G - P * P)
                       + math.sqrt(max(0.0, A * A * (G - P * P) ** 2
                                        - P2A2 * (G * G - P * P)))) / P2A2,
            lon)
        y = math.copysign(
            math.pi * abs(P * Q - A * math.sqrt(max(0.0, (A * A + 1) * P2A2 - Q * Q))) / P2A2,
            lat)
        return x, y


class _Azimuthal(_Projection):
    """Shared inverse for the azimuthal family, centered on (0°N, center
    meridian). Subclasses define the radius<->angular-distance relation."""

    def _c_of_rho(self, rho):
        raise NotImplementedError

    def _rho_of_c(self, c):
        raise NotImplementedError

    def inverse(self, X, Y):
        rho = np.sqrt(X * X + Y * Y)
        valid = rho <= self.half_w + _EPS
        # No clamp: equidistant's c = rho keeps growing past the rim,
        # wrapping around the sphere - the basis of its natural
        # extend-continuation (equal-area clips inside _c_of_rho itself).
        c = self._c_of_rho(rho)
        sin_c, cos_c = np.sin(c), np.cos(c)
        with np.errstate(divide="ignore", invalid="ignore"):
            ratio = np.where(rho > _EPS, sin_c / np.maximum(rho, _EPS), 1.0)
        lat = np.arcsin(np.clip(Y * ratio, -1, 1))
        lon = np.arctan2(X * sin_c, rho * cos_c)
        lon = np.where(rho > _EPS, lon, 0.0)
        return lon, lat, valid

    def forward(self, lon, lat):
        cos_c = math.cos(lat) * math.cos(lon)
        c = math.acos(max(-1.0, min(1.0, cos_c)))
        if c < 1e-8:
            return 0.0, 0.0
        rho = self._rho_of_c(c)
        if rho is None:
            return None
        k = rho / math.sin(c)
        return k * math.cos(lat) * math.sin(lon), k * math.sin(lat)


class AzimuthalEquidistant(_Azimuthal):
    id, label = "azimuthal_equidistant", "Azimuthal Equidistant"
    extend_mode = "natural"  # c = rho keeps going: worlds repeat in rings
    half_w = half_h = math.pi

    def x_extent(self, Y):
        # circular boundary of radius pi - used when the east-west-only
        # extend mode replaces the natural ring continuation
        return np.maximum(np.sqrt(np.clip(math.pi ** 2 - Y * Y, 0.0, None)), 1e-6)

    def _c_of_rho(self, rho):
        return rho

    def _rho_of_c(self, c):
        return c


class AzimuthalEqualArea(_Azimuthal):
    id, label = "azimuthal_equal_area", "Azimuthal Equal-Area"
    half_w = half_h = 2.0

    def x_extent(self, Y):
        # circular boundary of radius 2 (the rim is the antipode,
        # so any wrap across it is seamless)
        return np.maximum(np.sqrt(np.clip(4.0 - Y * Y, 0.0, None)), 1e-6)

    def _c_of_rho(self, rho):
        return 2 * np.arcsin(np.clip(rho / 2, -1, 1))

    def _rho_of_c(self, c):
        if c > math.pi - 1e-6:
            return None  # the antipode blows up to the full rim
        return 2 * math.sin(c / 2)


EARTH_RADIUS_KM = 6371.0

# (label, distance in km above the surface) shared between the View tab's
# distance combo and the Advanced Graphics benchmark; 0.0 = orthographic
# (infinite distance, the classic globe look). "custom" opens a spin box.
GLOBE_DISTANCE_PRESETS = [
    ("Orthographic (infinite distance)", 0.0),
    ("Low Earth orbit (~400 km, e.g. the ISS)", 400.0),
    ("Geostationary orbit (~35,786 km)", 35786.0),
    ("The Moon (~384,400 km)", 384400.0),
    ("The Sun (~149,600,000 km / 1 AU)", 149600000.0),
    ("Mars, average distance (~225,000,000 km)", 225000000.0),
    ("Custom", "custom"),
]


class Globe(_Azimuthal):
    # Orthographic (distance_km=None, the default): Earth as seen from
    # infinitely far away, centered on the center meridian. The far
    # hemisphere is hidden. Zoom and non-equatorial viewpoints are handled
    # generically: zoom by `reproject(zoom=...)`, view latitude by
    # wrapping in ObliqueAspect - so both work the same way for every
    # projection, not just the globe.
    #
    # With `distance_km` set, this becomes Snyder's General (Vertical
    # Near-Side) Perspective projection instead - Earth as seen from a
    # finite distance (low orbit, the Moon, the Sun...), which is what a
    # camera actually sees: less of the globe is in view the closer you
    # are, because the horizon is nearer. The (c, rho) pair this returns
    # is normalized by the disc radius at the horizon, `rho_max`, so the
    # limb always lands at plane radius 1 - the same half_w/half_h as the
    # orthographic case - meaning `reproject`'s zoom=1.0 scale (which only
    # depends on half_w/half_h) fits the screen identically at every
    # distance; only how much of the sphere fits inside that fixed disc
    # changes. As distance_km -> infinity this converges on the plain
    # orthographic formulas above (the P -> inf limit).
    id, label = "globe", "Globe"
    extend_mode = "none"  # nothing beyond the limb - it's behind the planet
    half_w = half_h = 1.0

    def __init__(self, distance_km: float | None = None):
        if distance_km and distance_km > 0:
            # P = distance from Earth's center in Earth radii.
            self.P = 1.0 + float(distance_km) / EARTH_RADIUS_KM
            self._c_horizon = math.acos(1.0 / self.P)
            self.rho_max = math.sqrt((self.P - 1.0) / (self.P + 1.0))
        else:
            self.P = None

    def _c_of_rho(self, rho):
        if self.P is None:
            return np.arcsin(np.clip(rho, -1, 1))
        # Solve rho_max*rho_n*(P - cos c) = (P-1) sin c for cos c = u via
        # the quadratic obtained by squaring both sides (valid since both
        # sides are non-negative over the visible cap 0 <= c <= c_horizon).
        raw = np.clip(rho, 0.0, 1.0) * self.rho_max
        P = self.P
        a = raw ** 2 + (P - 1.0) ** 2
        b = -2.0 * raw ** 2 * P
        c0 = raw ** 2 * P ** 2 - (P - 1.0) ** 2
        disc = np.clip(b * b - 4 * a * c0, 0.0, None)
        u = np.clip((-b + np.sqrt(disc)) / (2 * a), -1.0, 1.0)
        return np.arccos(u)

    def _rho_of_c(self, c):
        if self.P is None:
            if c > math.pi / 2:
                return None  # on the far side
            return math.sin(c)
        if c > self._c_horizon:
            return None  # beyond the horizon at this distance
        raw = math.sin(c) * (self.P - 1.0) / (self.P - math.cos(c))
        return raw / self.rho_max


class ObliqueAspect(_Projection):
    """Wraps any projection so its center sits on (center_lat, center
    meridian) instead of (0, center meridian): coordinates are rotated on
    the sphere before/after the base projection (Snyder's general oblique
    transformation, a rotation about the axis pointing east at the map
    center). Gives every projection a movable view latitude - the globe's
    tilt, an oblique Mollweide, a pole-centered equirectangular, etc."""

    def __init__(self, base: _Projection, center_lat_deg: float):
        self.base = base
        self.id = base.id
        self.label = base.label
        self.half_w = base.half_w
        self.half_h = base.half_h
        self.extend_mode = base.extend_mode
        self.x_extent = base.x_extent
        lat0 = math.radians(max(-90.0, min(90.0, float(center_lat_deg))))
        self._sin0, self._cos0 = math.sin(lat0), math.cos(lat0)

    def inverse(self, X, Y):
        lon_r, lat_r, valid = self.base.inverse(X, Y)
        # Rotated frame -> true coords (inverse rotation, angle -lat0).
        sin_lat, cos_lat = np.sin(lat_r), np.cos(lat_r)
        x = cos_lat * np.cos(lon_r)
        y = cos_lat * np.sin(lon_r)
        z = sin_lat
        x2 = x * self._cos0 - z * self._sin0
        z2 = z * self._cos0 + x * self._sin0
        lat = np.arcsin(np.clip(z2, -1.0, 1.0))
        lon = np.arctan2(y, x2)
        return lon, lat, valid

    def forward(self, lon, lat):
        # True coords -> rotated frame, then the base projection.
        x = math.cos(lat) * math.cos(lon)
        y = math.cos(lat) * math.sin(lon)
        z = math.sin(lat)
        x2 = x * self._cos0 + z * self._sin0
        z2 = z * self._cos0 - x * self._sin0
        lat_r = math.asin(max(-1.0, min(1.0, z2)))
        lon_r = math.atan2(y, x2)
        return self.base.forward(lon_r, lat_r)


class GlobeAntipode(_Projection):
    """Sentinel entry only, so it lists in the GUI/CLI like a normal
    projection - the actual two-globe-side-by-side composition (the
    user's chosen viewpoint next to its antipode) is handled specially in
    render.render_image *before* any projection is resolved, by rendering
    two ordinary "globe" views and pasting them side by side. This class's
    inverse/forward are never called."""
    id, label = "globe_antipode", "Globe: Day & Night (Antipode)"
    extend_mode = "none"
    half_w = half_h = 1.0

    def inverse(self, X, Y):
        raise NotImplementedError(
            "globe_antipode is composed in render.py, not warped directly")

    def forward(self, lon, lat):
        raise NotImplementedError(
            "globe_antipode is composed in render.py, not warped directly")


ZOOM_MIN, ZOOM_MAX = 0.5, 8.0


PROJECTIONS: dict[str, _Projection] = {p.id: p for p in [
    Globe(), Equirectangular(), VanDerGrinten(), Miller(), Mercator(),
    TransverseMercator(), Robinson(), Mollweide(), Hammer(), Sinusoidal(),
    AzimuthalEquidistant(), AzimuthalEqualArea(), GlobeAntipode(),
]}

# What the GUI/CLI expose: every real projection plus "random".
RANDOM_ID = "random"
# Never chosen by "random": equirectangular is the fast-path baseline, and
# globe_antipode is a composed sentinel with no real inverse/forward.
_RANDOM_EXCLUDE = ("equirectangular", "globe_antipode")


def display_choices() -> list[tuple[str, str]]:
    choices = [(p.id, p.label) for p in PROJECTIONS.values()]
    choices.append((RANDOM_ID, "Random (changes every update)"))
    return choices


def resolve(projection_id: str) -> _Projection:
    """Map an id (possibly 'random' or unknown) to a concrete projection."""
    if projection_id == RANDOM_ID:
        return PROJECTIONS[random.choice([k for k in PROJECTIONS
                                          if k not in _RANDOM_EXCLUDE])]
    return PROJECTIONS.get(projection_id, PROJECTIONS["equirectangular"])


def _sample_bilinear(src: np.ndarray, lon: np.ndarray, lat: np.ndarray) -> np.ndarray:
    """Sample an equirectangular RGB array at (lon, lat) radians, bilinear,
    wrapping longitude and clamping latitude."""
    h, w = src.shape[:2]
    fx = (lon / (2 * math.pi) + 0.5) * w - 0.5
    fy = (0.5 - lat / math.pi) * h - 0.5

    x0 = np.floor(fx).astype(np.int64)
    y0 = np.floor(fy).astype(np.int64)
    wx = (fx - x0)[..., None].astype(np.float32)
    wy = (fy - y0)[..., None].astype(np.float32)

    x0w, x1w = x0 % w, (x0 + 1) % w
    y0c = np.clip(y0, 0, h - 1)
    y1c = np.clip(y0 + 1, 0, h - 1)

    top = src[y0c, x0w] * (1 - wx) + src[y0c, x1w] * wx
    bot = src[y1c, x0w] * (1 - wx) + src[y1c, x1w] * wx
    return (top * (1 - wy) + bot * wy).astype(np.uint8)


def _sample_nearest(src: np.ndarray, lon: np.ndarray, lat: np.ndarray) -> np.ndarray:
    """Nearest-neighbour variant of _sample_bilinear - about 3x faster,
    slightly blockier; selectable through the benchmark window."""
    h, w = src.shape[:2]
    x = (np.round((lon / (2 * math.pi) + 0.5) * w - 0.5).astype(np.int64)) % w
    y = np.clip(np.round((0.5 - lat / math.pi) * h - 0.5).astype(np.int64), 0, h - 1)
    return src[y, x]


# The inverse mapping (which lon/lat each output pixel shows) depends only
# on the view - projection, zoom, tilt/pan, fit, canvas size - not on the
# time of day, so between auto-updates it's identical. Caching it skips
# the entire per-pixel projection math on repeat renders; only the
# sampling remains. A 4K entry is ~100 MB (two float32 grids + a bool
# mask), so keep just a couple.
_WARP_CACHE: dict[tuple, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
_WARP_CACHE_MAX = 3


def extend_plane(proj: _Projection, Xg: np.ndarray, Yg: np.ndarray,
                 wrap_poles: bool = True):
    """Fold arbitrary plane coordinates back into the projection's valid
    region, implementing the "world carries on past the map edge"
    continuation for extend_mode "fold"/"fold_x_only" (see _Projection).

    Vertically (when `wrap_poles`): a triangle-wave reflection at the
    pole lines (±half_h); each crossing is going over a pole, so odd
    crossings add a 180° longitude shift (half the local wrap period).
    With wrap_poles off, Y passes through untouched - rows beyond the
    poles stay out-of-region and show the background. Horizontally: wrap
    with the region's local width at that (folded) height, putting the
    wrap seam exactly on the ±180° meridian so content flows across it."""
    hh = proj.half_h
    if wrap_poles and proj.extend_mode == "fold":
        t = np.mod(Yg + hh, 4 * hh)
        Yf = np.where(t <= 2 * hh, t - hh, 3 * hh - t)
        over_pole = t > 2 * hh
    else:  # east-west only, or the projection extends vertically itself
        Yf = Yg
        over_pole = np.zeros(Yg.shape, dtype=bool)

    xm = proj.x_extent(np.clip(Yf, -hh, hh))
    Xs = Xg + np.where(over_pole, xm, 0.0)
    Xf = np.mod(Xs + xm, 2 * xm) - xm
    return Xf, Yf


def plane_scale(proj: _Projection, width: int, height: int, zoom: float = 1.0,
                scale_mult: float = 1.0) -> float:
    """Canvas pixels per plane unit (a radian at the map's center)."""
    zoom = max(ZOOM_MIN, min(ZOOM_MAX, float(zoom)))
    # `scale_mult` deliberately bypasses the user-zoom clamp: the globe's
    # scale modes (fit width/height, true angular size from the viewing
    # distance) legitimately need factors far outside 0.5-8x - a
    # realistic Earth seen from Neptune is a fraction of a pixel.
    return (min(width / (2 * proj.half_w), height / (2 * proj.half_h))
            * zoom * max(1e-9, float(scale_mult)))


def _canvas_lonlat(proj: _Projection, px: np.ndarray, py: np.ndarray,
                   scale: float, fit: str, pan_y: float):
    """(lon, lat, valid) in radians, relative to the map's center, at canvas
    positions px (columns) x py (rows), measured from the canvas center."""
    Xg, Yg = np.meshgrid(px / scale, pan_y - py / scale)

    full = fit == "extend"
    east_west = fit == "extend_x"
    extend = (full or east_west) and proj.extend_mode != "none"
    if extend:
        if proj.extend_mode in ("fold", "fold_x_only"):
            Xg, Yg = extend_plane(proj, Xg, Yg, wrap_poles=full)
        elif east_west and proj.id == "azimuthal_equidistant":
            # East-west-only replaces the natural ring continuation
            # with the same horizontal wrap the others use.
            Xg, Yg = extend_plane(proj, Xg, Yg, wrap_poles=False)

    lon, lat, valid = proj.inverse(Xg, Yg)
    if extend:
        if full:
            # The continuation covers the whole canvas by
            # construction: "natural" inverses are defined everywhere,
            # and folded coordinates always land in-region (up to
            # float noise at the seams).
            valid = np.ones(valid.shape, dtype=bool)
        else:
            # Horizontal coverage is guaranteed by the wrap; the
            # projection's own vertical bounds decide the rest, so
            # nothing continues past the poles.
            valid = np.abs(Yg) <= proj.half_h + _EPS
    return (np.nan_to_num(lon, nan=0.0).astype(np.float32),
            np.nan_to_num(lat, nan=0.0).astype(np.float32), valid)


def visible_box(proj: _Projection, width: int, height: int, fit: str = "fit",
                pan_y: float = 0.0, zoom: float = 1.0, scale_mult: float = 1.0,
                shown=(0.0, 0.0, 1.0, 1.0)):
    """(west, south, east, north) in degrees, longitudes relative to the
    map's center, of what the canvas shows, or None for nothing. `shown` is
    the part of the canvas that counts, as fractions."""
    scale = plane_scale(proj, width, height, zoom, scale_mult)
    lon, lat, valid = _canvas_lonlat(
        proj, (np.linspace(shown[0], shown[2], 65) - 0.5) * width,
        (np.linspace(shown[1], shown[3], 65) - 0.5) * height, scale, fit, pan_y)
    if not valid.any():
        return None
    lon, lat = np.degrees(lon[valid]), np.degrees(lat[valid])
    return float(lon.min()), float(lat.min()), float(lon.max()), float(lat.max())


def _lay_on(out: np.ndarray, part, lon: np.ndarray, lat: np.ndarray) -> None:
    """Blend a finer picture of a part of the world into the sampled rows
    `out`. `part` = (RGB array, west relative to the map's center, north,
    pixels per degree east-west, the same north-south, rim in degrees)."""
    src, west, north, per_x, per_y, rim = part
    h, w = src.shape[:2]
    x = ((np.degrees(lon) - west) % 360.0) * per_x - 0.5
    y = (north - np.degrees(lat)) * per_y - 0.5
    edge = np.minimum(np.minimum(x, w - 1 - x) / per_x,
                      np.minimum(y, h - 1 - y) / per_y) / rim
    inside = edge > 0
    if not inside.any():
        return
    everywhere = inside.all()
    if not everywhere:
        x, y, edge = x[inside], y[inside], edge[inside]
    x0, y0 = x.astype(np.int32), y.astype(np.int32)
    wx, wy = (x - x0)[..., None], (y - y0)[..., None]
    x1, y1 = np.minimum(x0 + 1, w - 1), np.minimum(y0 + 1, h - 1)
    fine = ((src[y0, x0] * (1 - wx) + src[y0, x1] * wx) * (1 - wy)
            + (src[y1, x0] * (1 - wx) + src[y1, x1] * wx) * wy)
    mix = np.minimum(edge, 1.0)[..., None]
    if everywhere:
        out[:] = fine * mix + out * (1 - mix) + 0.5
    else:
        out[inside] = fine * mix + out[inside] * (1 - mix) + 0.5


def lay_on_flat(world: Image.Image, part) -> None:
    """The same for a plain equirectangular image of the world, in place."""
    src, west, north, per_x, per_y, rim = part
    h, w = src.shape[:2]
    kx, ky = world.width / 360.0, world.height / 180.0
    x0, y0 = (west + 180) * kx, (90 - north) * ky
    x1, y1 = x0 + w / per_x * kx, y0 + h / per_y * ky
    left, top = math.ceil(x0), max(0, math.ceil(y0))
    size = math.floor(x1) - left, min(world.height, math.floor(y1)) - top
    if min(size) < 2:
        return
    fine = Image.fromarray(src).resize(size, Image.BICUBIC, box=(
        (left - x0) / kx * per_x, (top - y0) / ky * per_y,
        min(w, (left - x0 + size[0]) / kx * per_x),
        min(h, (top - y0 + size[1]) / ky * per_y)))
    across = np.arange(size[0]) + 0.5 + left - x0
    down = np.arange(size[1]) + 0.5 + top - y0
    edge = np.minimum(
        np.minimum(across, x1 - x0 - across)[None] / kx,
        np.minimum(down, y1 - y0 - down)[:, None] / ky) / rim
    mask = Image.fromarray((np.clip(edge, 0, 1) * 255 + 0.5).astype(np.uint8))
    for turn in (0, -world.width):  # it may go on at the other side
        world.paste(fine, (left + turn, top), mask)


def reproject(equirect: Image.Image, proj: _Projection, width: int, height: int,
              background: tuple[int, int, int] = (0, 0, 0),
              background_layer: np.ndarray | None = None,
              zoom: float = 1.0, fit: str = "fit", pan_y: float = 0.0,
              sampling: str = "bilinear", pace=None, cache_key: tuple | None = None,
              scale_mult: float = 1.0, part=None):
    """Project a (already re-centered) equirectangular composite onto a
    width x height canvas, letterboxed on `background` (or, if
    `background_layer` is given, on that full-canvas HxWx3 image - used
    for the star-field backdrop). `zoom` scales the projection on the
    canvas: >1 crops in around the map center, <1 shrinks it. With
    fit="extend" the projection keeps its normal scale but continues past
    its own edges - the world wraps across ±180° and over the poles,
    repeating until the canvas edge, so no background is visible (except
    around the globe, which has no continuation). fit="extend_x" is the
    same but east-west only: nothing continues past the poles, so the
    area above/below them keeps the background. `pan_y` slides the view
    vertically in plane units - the plane point (0, pan_y) lands at the
    canvas center. That's the "don't curve the equator" way of centering
    a latitude: the projection keeps its normal (equatorial) aspect and
    the camera just moves up/down it, instead of tilting the sphere.
    `part` is a finer picture of some of the world to lay on top (_lay_on).
    Returns the image and a to_xy(rel_lon_deg, lat_deg) -> (x, y)|None
    function for placing markers in canvas coordinates."""
    scale = plane_scale(proj, width, height, zoom, scale_mult)
    cx, cy = width / 2.0, height / 2.0

    def where(rows: slice):
        return _canvas_lonlat(
            proj, np.arange(width, dtype=np.float64) + 0.5 - cx,
            np.arange(rows.start, rows.stop, dtype=np.float64) + 0.5 - cy,
            scale, fit, pan_y)

    cached = _WARP_CACHE.get(cache_key) if cache_key is not None else None
    if cached is None and cache_key is not None:
        cached = where(slice(0, height))
        while len(_WARP_CACHE) >= _WARP_CACHE_MAX:
            _WARP_CACHE.pop(next(iter(_WARP_CACHE)))
        _WARP_CACHE[cache_key] = cached

    src = np.asarray(equirect.convert("RGB"))
    out = np.empty((height, width, 3), dtype=np.uint8)
    if background_layer is not None:
        out[:] = background_layer
    else:
        out[:] = np.array(background, dtype=np.uint8)

    sample = _sample_nearest if sampling == "nearest" else _sample_bilinear
    # Sample in horizontal bands: with a pacer this spreads the heaviest
    # per-pixel work into small slices with breathing room between them.
    # Without a cache (a one-off, possibly huge image) they save memory too.
    bands = 8 if pace is not None or cached is None else 1
    step = max(1, math.ceil(height / bands))
    for row in range(0, height, step):
        sl = slice(row, min(height, row + step))
        lon, lat, v = where(sl) if cached is None else (a[sl] for a in cached)
        sampled = sample(src, lon, lat)
        if part is not None:
            for at in range(0, sampled.shape[0], 128):  # for the memory
                _lay_on(sampled[at:at + 128], part, lon[at:at + 128],
                        lat[at:at + 128])
        out[sl][v] = sampled[v]
        if pace is not None:
            pace()

    def to_xy(rel_lon_deg: float, lat_deg: float):
        result = proj.forward(math.radians(rel_lon_deg), math.radians(lat_deg))
        if result is None:
            return None
        x, y = result
        # Clip against the canvas rather than the projection-plane bounds:
        # a zoomed globe legitimately produces plane coords beyond half_w
        # that are still on screen, and forward() already returns None for
        # genuinely hidden points.
        px, py = int(cx + x * scale), int(cy - (y - pan_y) * scale)
        if px < 0 or px >= width or py < 0 or py >= height:
            return None
        return px, py

    return Image.fromarray(out, mode="RGB"), to_xy
