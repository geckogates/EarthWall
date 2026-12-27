"""
Keeps the optional live-data caches (clouds, per-city weather, earthquakes,
hurricanes) warm on one dedicated background thread, independent of the
render/update cycle.

Why this exists: clouds.get_cloud_layer(), weather.get_weather(), and
hazards.fetch_hazards() are all self-throttled (their own TTL + failure
backoff) and safe to call from a render thread - but "safe" still meant
"blocks the calling thread for however long the network takes" whenever a
TTL had just expired. During active hurricane season that could mean
several sequential multi-second NOAA/USGS requests stacking up on what the
user expects to be a routine wallpaper refresh (see fetch_hazards' own
docstring for the worst-case chain).

DataRefresher moves that entire concern off the render path: it polls the
same get_*()/fetch_hazards() calls on its own loop, and the render worker
just reads the latest result via snapshot() - a lock-protected dict copy,
never a network call.

Built on plain Python `threading`, not QThread - no Qt dependency, so this
stays usable from a non-GUI context (e.g. a future CLI daemon) without
pulling in PySide6.
"""
from __future__ import annotations

import threading

from . import clouds as clouds_module
from . import realview
from . import weather as weather_module
from .hazards import fetch_hazards

# How often the background loop wakes up to re-check whether anything is
# due for a refresh. Deliberately much shorter than any individual
# feature's own TTL (15-180 min) - the underlying get_*() calls are cheap
# no-ops when their own cache is still fresh, so polling often just costs
# a few dict/time comparisons and only actually reaches the network when a
# real refresh is due.
POLL_SECONDS = 20

_EMPTY_SNAPSHOT = {
    "complete": False,      # True once every feed has had its first try
    "cloud_layer": None,
    "weather_by_city": {},
    "earthquakes": None,
    "hurricanes": None,
    "storm_positions": None,
}


class DataRefresher:
    """One instance shared by every render worker (full-res and preview
    alike) for the lifetime of the app. Start it once at startup, call
    update_context() whenever settings/cities change, and stop() it on
    shutdown."""

    def __init__(self, settings: dict, cities: list[dict]):
        self._lock = threading.Lock()
        self._settings = dict(settings)
        self._cities = list(cities)
        self._snapshot = dict(_EMPTY_SNAPSHOT)
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="earthwall-data-refresh", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        """Signal the loop to exit. Doesn't block - any fetch already in
        flight is left to finish on its own (they're all best-effort and
        bounded by their own request timeout, never worth joining on at
        shutdown)."""
        self._stop_event.set()
        self._wake_event.set()
        realview.stop()

    def update_context(self, settings: dict, cities: list[dict]) -> None:
        """Called from the main thread whenever settings/cities change -
        copies them in (rather than sharing the live objects across
        threads) and wakes the loop immediately, so e.g. just-enabled
        hurricane markers get their first fetch right away instead of
        waiting out the rest of the current poll interval."""
        with self._lock:
            self._settings = dict(settings)
            self._cities = list(cities)
        self._wake_event.set()

    def wake(self) -> None:
        """Have a look now whether anything is due."""
        self._wake_event.set()

    def snapshot(self) -> dict:
        """Instant, network-free read of the latest fetched data - what
        a render should use instead of calling get_cloud_layer() /
        get_weather() / fetch_hazards() directly."""
        with self._lock:
            return dict(self._snapshot)

    def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._refresh_once()
            except Exception:
                pass  # best-effort, like every fetch it wraps
            self._wake_event.wait(POLL_SECONDS)
            self._wake_event.clear()

    def _refresh_once(self) -> None:
        with self._lock:
            settings = dict(self._settings)
            cities = list(self._cities)

        realview.tick(settings)

        cloud_layer = None
        if settings.get("live_clouds") and not realview.drawn_with(settings):
            source = settings.get("cloud_source", "noaa")
            # A new layer can take a while (see get_cloud_layer). At startup,
            # show the one from last time until it's there.
            with self._lock:
                empty = self._snapshot["cloud_layer"] is None
            if empty:
                try:
                    cached = clouds_module.get_cloud_layer(
                        source=source, cached_only=True)
                except Exception:
                    cached = None
                with self._lock:
                    self._snapshot = {**self._snapshot, "cloud_layer": cached}
            try:
                cloud_layer = clouds_module.get_cloud_layer(
                    max_age=max(5, int(settings.get(
                        "cloud_refresh_minutes", 180))) * 60,
                    check_newer=bool(settings.get(
                        "cloud_check_on_render", False)),
                    source=source)
            except Exception:
                cloud_layer = None

        weather_by_city = {}
        for i, city in enumerate(cities):
            if not city.get("show_weather"):
                continue
            try:
                reading = weather_module.get_weather(city["lat"], city["lon"])
            except Exception:
                reading = None
            if reading is not None:
                weather_by_city[i] = reading

        earthquakes, hurricanes = fetch_hazards(settings)

        # "Follow strongest storm" center mode needs storm positions even
        # when hurricane markers themselves are switched off - fetch_hazards
        # only fetches hurricanes when show_hurricanes is on, so cover that
        # gap here rather than leaving it for the render path to fetch
        # on-demand (which would reintroduce exactly the network-on-render
        # stall this whole module exists to avoid).
        storm_positions = hurricanes
        if storm_positions is None and settings.get("center_mode") == "storm":
            try:
                from .hazards import get_hurricanes
                storm_positions = get_hurricanes(
                    ttl=max(1, int(settings.get(
                        "hazard_scan_minutes", 30))) * 60)
            except Exception:
                storm_positions = None

        with self._lock:
            self._snapshot = {
                "complete": True,
                "cloud_layer": cloud_layer,
                "weather_by_city": weather_by_city,
                "earthquakes": earthquakes,
                "hurricanes": hurricanes,
                "storm_positions": storm_positions,
            }
