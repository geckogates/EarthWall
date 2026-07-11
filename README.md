# earthwall

A live, real-time Earth wallpaper for Linux (and Windows): flat
equirectangular map, astronomically accurate day/night terminator,
night-side city lights, labeled markers showing the current local time
in cities you choose, and now a proper desktop app to manage it all.

Built as a Linux-native alternative to DeskSoft's EarthView, using real
NASA Blue Marble / Black Marble imagery.

## What's in the GUI

- **Live preview** of the current render, with a one-click "Update Now"
  and a pause/resume toggle for the auto-update loop.
- **Map picker** - switch between the bundled seasonal maps (July/December
  Blue Marble), or **import your own** day/night image pair. Almost any
  image format works (JPEG, PNG, BMP, TIFF, WEBP, GIF) - it's decoded and
  converted automatically. If you only supply a day map, the bundled
  night-lights map is paired with it automatically.
- **Map projections** - render the world as a plain equirectangular map
  or warp it into Van der Grinten, Robinson, Mollweide, Hammer, Miller,
  Mercator, Transverse Mercator, Sinusoidal, Azimuthal Equidistant,
  Azimuthal Equal-Area, or an orthographic **Globe** view - plus a Random
  mode that picks a new projection every update. A colour picker sets the
  background around non-rectangular projections.
- **Map re-centering** - click anywhere on a mini world map to center the
  view over that spot (longitude *and* latitude - click the North Pole and
  the view looks straight down on it), with sliders/spinners and quick
  presets (Americas, Atlantic, Asia, Pacific, poles, equator) - or have
  the map follow the sun or moon automatically, centered on the subsolar
  point (permanent noon) or its antipode (permanent midnight), optionally
  tracking latitude too so the globe is seen from directly above the sun
  (fully lit, no visible shadow).
- **City manager** - add/edit/remove city markers through a proper form,
  with a searchable built-in database of ~3,100 world cities - every city
  of 200,000+ people plus every national capital (pick one and its
  coordinates/timezone fill in automatically) - plus full manual entry
  for anywhere not listed.
- **Weather & events** (optional) - a free, near-real-time global cloud
  layer (updates every ~3 hours, opacity slider, data age shown in the
  GUI), active tropical cyclones from the NOAA National Hurricane Center
  (name, class, wind speed - with a center mode that follows the
  strongest storm), and recent earthquakes from the USGS feed
  (magnitude-scaled dots, minimum magnitude and time window adjustable).
- **Effects** - a moon phase icon (astronomically current, corner of your
  choice), a star field filling the space around non-rectangular
  projections, and a warm twilight glow along the terminator.
- **View controls for every projection** - zoom (0.5x-8x) and a movable
  view point along both latitude and longitude work for *all* projections,
  not just the globe: an oblique Mollweide, a pole-centered
  equirectangular, a zoomed-in Robinson… The bundled Blue Marble maps can
  be upgraded to 10800x5400 (see `tools/fetch_hires_maps.py`) so zoomed
  views stay sharp. There's also a **rotating** center mode that drifts
  the view around the planet over time (speed adjustable; motion advances
  each wallpaper update, so shorten the update interval for smoother
  rotation).
- **Fill the screen** - any projection can be scaled up until no
  letterbox background is visible anywhere (a Van der Grinten or globe
  that covers every pixel of the monitor), instead of fitting inside it.
- **Multi-monitor** (optional) - span one view across all monitors
  combined (the center of the combined layout is the view center), or
  give **each monitor its own view** - projection, center point, zoom and
  fill per screen, chosen on a clickable diagram of your monitor layout;
  the per-monitor views are composed into one spanned image behind the
  scenes. Supported on Windows and GNOME/Cinnamon; KDE, XFCE and other
  desktops currently keep the single-image behaviour.
- **Runs from the system tray** - closing the window just hides it; the
  wallpaper keeps auto-updating in the background. Right-click the tray
  icon for quick actions.
- **Start at login** - one checkbox, no manual systemd setup required.

## Install

Linux:

```bash
cd earthwall
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

Windows (PowerShell or cmd):

```powershell
cd earthwall
python -m venv venv
venv\Scripts\activate
pip install -r requirements.txt
```

## Run it

```bash
./run_gui.sh      # Linux
run_gui.bat       # Windows
```

(or, equivalently: activate the venv and run `python -m earthwall.gui`)

**First run: download the maps.** The map imagery isn't stored in this
repository (it's ~125 MB of freely available NASA / Solar System Scope
imagery) - on first launch the app opens the **Maps** tab, where
**Download Built-in Maps** fetches everything in one click. Command-line
users can run `python tools/fetch_hires_maps.py` instead. Already-installed
sets are skipped, so re-running only downloads what's missing.

On Linux, the first launch also adds Earthwall to your applications menu,
so after that first run you can just search for "Earthwall" in your app
launcher like any other program - no terminal needed.

A tray icon appears (a little cropped globe). The settings window opens
automatically the first time; after that, click the tray icon to
show/hide it. Use the **General** tab to turn on "Start automatically
when I log in" once you're happy with your setup.

## Adding cities

Cities tab → **Add City…** → start typing a name in the search box (e.g.
"Tokyo") and pick it from the suggestions - coordinates and timezone
fill in automatically. Pick a marker colour and hit OK. For a city not
in the built-in list, just fill in the name/latitude/longitude/timezone
fields directly (run `timedatectl list-timezones` in a terminal if you
need to look up the exact timezone name).

## Adding your own map

Map & View tab → **Import New Map…** → choose a day-view image (ideally
a flat, 2:1 width:height equirectangular map - the app will gently warn
you if the aspect ratio looks unusual, but won't stop you). A night map
is optional. Give it a name and hit OK - it becomes another entry in the
map list, selectable and deletable like any other (built-in maps can't
be deleted).

## Advanced / headless use (no GUI)

The original command-line tool still works standalone, useful for
servers or scripting:

```bash
python -m earthwall.cli --once --no-wallpaper --output ~/test.png
python -m earthwall.cli --interval 300   # run as a foreground daemon
```

See `python -m earthwall.cli --help` for all options. It reads/writes
the same `~/.config/earthwall/cities.json` the GUI uses, so switching
between the two is seamless.

## How it works

- `earthwall/sun.py` calculates the "subsolar point" (where the sun is
  directly overhead) using the standard NOAA solar position formulas.
- `earthwall/render.py` blends the day and night maps together across a
  soft twilight band along the terminator, optionally re-centers the map
  on a chosen longitude, layers in live clouds if enabled, and draws city
  markers on top.
- `earthwall/projections.py` holds the map projections as pure math:
  for each projection an inverse transform (output pixel -> lon/lat, used
  to warp the flat map with numpy) and a forward transform (lon/lat ->
  pixel, used to place city markers). Formulas follow Snyder's *Map
  Projections: A Working Manual*.
- `earthwall/maps.py` manages built-in and user-imported map sets, and
  handles decoding/validating whatever image format you throw at it.
- `earthwall/clouds.py` fetches the optional live cloud layer, failing
  quietly (and falling back to a cached copy) if there's no internet.
- `earthwall/wallpaper.py` detects your desktop environment (GNOME, KDE
  Plasma, XFCE, Cinnamon, MATE, a generic X11 WM, or Windows) and sets
  the rendered image as your wallpaper the right way for each.
- `earthwall/gui.py` + `earthwall/gui_main_window.py` are the PySide6
  desktop app: a system tray icon plus a settings window, with renders
  running on a background thread so the UI never freezes.
- `earthwall/autostart.py` manages the start-at-login entry: on Linux an
  XDG autostart `.desktop` file (plus an application-menu entry), on
  Windows a per-user `Run` registry value.

## Attribution

Day and night map imagery is NASA's public-domain "Blue Marble" and
"Black Marble" (city lights) datasets. The bundled stylized map is from
Solar System Scope (https://www.solarsystemscope.com/textures/),
licensed CC BY 4.0. The optional live cloud layer is sourced from the
free live-cloud-maps project
(https://github.com/matteason/live-cloud-maps), built on public
satellite data. The built-in city database is derived from GeoNames
(https://www.geonames.org/), licensed CC BY 4.0.
