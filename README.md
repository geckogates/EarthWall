![EarthWall](assets/Icon/Transparent/convertico-icon-transparent_128x128.png)
# EarthWall

A live, real-time Earth wallpaper for Linux (and Windows): flat
equirectangular map, astronomically accurate day/night terminator,
night-side city lights, and richly customisable city markers showing
local time, current weather, and personal notes — all managed through a
proper desktop app.

Built as a Linux-native alternative to DeskSoft's EarthView, using real
NASA Blue Marble / Black Marble imagery.

This fork ([geckogates/EarthWall](https://github.com/geckogates/EarthWall))
adds on top of [sungam3d/EarthWall](https://github.com/sungam3d/EarthWall):

- **Native Windows support** — wallpaper setting (IDesktopWallpaper /
  SystemParametersInfoW, with span support), start-at-login via the HKCU
  Run key, Win32 monitor enumeration, fullscreen-game detection, and
  display-sleep pause with instant catch-up on wake.
- **Map projections** — Van der Grinten, Robinson, Mollweide, Hammer,
  Miller, Mercator, Transverse Mercator, Sinusoidal, azimuthal views, and
  an orthographic/perspective **Globe** (with a real viewing distance:
  low orbit up to lunar distance and beyond), plus a side-by-side
  Globe + antipode mode. Zoom and an oblique view latitude work for every
  projection, and any projection can extend past its edges to fill the
  screen.
- **Solar-system viewpoints** — center the view on the sun/moon sub-point
  or its antipode, follow the strongest hurricane, drift (rotate) over
  time, or track "what does Earth look like from Mars right now" for any
  planet (real current sub-point and distance).
- **Sky effects** — star-field background, thin physically-styled
  atmosphere shell on the globe limb, warm twilight glow, moonlight on
  the night side, moon-phase corner icon, sun/moon ground markers.
- **Advanced graphics** — supersampling anti-aliasing, per-step
  resampling method choices, output format, render CPU priority, paced
  (spread-over-time) auto-renders, and a built-in pipeline benchmark.
- **Extra downloadable maps** — the four seasonal Blue Marble months at
  10800x5400 plus a stylized map, fetched on demand from the Maps tab.

## Screenshots

### Desktop wallpaper examples

![Full desktop screenshot 1](assets/screenshots/SS-01.png)
![Full desktop screenshot 2](assets/screenshots/SS-02.png)
![Full desktop screenshot 3](assets/screenshots/SS-03.png)
![Full desktop screenshot 4](assets/screenshots/SS-04.png)

### Application interface

**General tab**

![General tab](assets/screenshots/SS-General.jpg)

**Map & Views tab**

![Map & Views tab](assets/screenshots/SS-Map-Views.jpg)

**Cities tab**

![Cities tab](assets/screenshots/SS-Cities.jpg)

> The app is organised into five tabs: **General** (update interval,
> resolution, start-at-login, start-in-tray), **Map & View** (map picker,
> draggable map-center dot, day/night edge and darkness), **Clouds &
> Weather** (live cloud overlay, cloud opacity/density, night-side
> toggle, temperature units), **Displays** (multi-monitor mode, per-
> monitor zoom/placement, void fill), and **Cities** (all city markers).
> Every slider throughout the app has a matching number box for typing an
> exact value.

## What's in the GUI

### Live preview and updates

- **Save Image** — what the wallpaper shows now as a 4K or 8K picture
  (PNG or JPEG), with or without the labels (cities, storms,
  earthquakes, sun and moon markers).
- **Live preview** of the current render, matched to your screen's
  aspect ratio (no resizing or flicker as settings change), with a
  one-click "Update Now", a pause/resume toggle, and a countdown to the
  next automatic update.
- The preview re-renders instantly (at low resolution) whenever you
  change any setting, with an overlay busy indicator while it works — the
  progress bar is drawn *over* the preview so it never causes layout to
  shift.
- **Flicker-free wallpaper updates** — renders are written atomically
  and alternate between two files, so the image your desktop is
  displaying is never touched mid-write. No more flash-to-black
  transitions; you get your desktop environment's normal near-instant
  wallpaper swap.
- **Click-to-jump sliders** everywhere — click anywhere on a slider's
  groove to jump the handle there instantly, or drag as normal.

### Maps and rendering

- **Map picker** — switch between the bundled seasonal maps (July /
  December Blue Marble), or **import your own** day/night image pair.
  Almost any image format works (JPEG, PNG, BMP, TIFF, WEBP, GIF) —
  it's decoded and converted automatically. If you only supply a day
  map, the bundled night-lights map is paired with it automatically.
- **Map re-centering** — a draggable red dot on a small world map lets
  you pick the exact point that sits at the centre of your wallpaper:
  left/right for longitude, up/down for latitude. Quick presets
  (Americas, Atlantic, Asia, Pacific / Australia) jump the dot, and X/Y
  number boxes let you type precise coordinates.
- **Day/night edge softness slider** — from a crisp terminator line to
  a wide, soft dusk band.
- **Night side darkness slider** — controls how dark the unlit half of
  the world gets. City lights always stay bright and vivid; only the
  unlit landscape and ocean darken, so you can dial from a soft
  "blue-hour" look through to a genuine deep-black night with just
  glowing cities.
- **Night-side toggle** — turn the whole day/night effect off for a
  flat, evenly-lit daytime map everywhere, if you prefer it.
- **Live cloud overlay** (optional) — a free, near-real-time global
  cloud layer, built by EarthWall itself from NOAA's hourly satellite
  pictures (or, if you prefer, a ready-made map that updates every ~3
  hours; it is also the backup). Two independent controls:
  **opacity** (how solid the cloud appears) and **density** (how much
  of the sky is covered — thins the wispy cloud away first, keeping
  storm cores, so you get visible weather without the whole map being
  blanked out under overcast). If a refresh fails (offline, service
  hiccup), the last good cloud layer keeps being used rather than
  clouds blinking off.
- **Real view** (optional, last in the World map list) — no pre-rendered
  map and no painted-on clouds, but the Earth as weather satellites
  photographed it in the last half hour, in the colours of NASA's EPIC
  camera. Five satellites cover the day side (GOES-18 and -19,
  Himawari-9, GK-2A, Meteosat). The night side shows city lights (from
  the last nights' low-orbit pictures) under the clouds of now. New
  pictures every 30 minutes (10 minutes to 3 hours to choose from), made
  by a separate low-priority process, and only while Real view is in
  use. Each set is a download of about 220 MB (some 10 GB a day at 30
  minutes) and one or two minutes of processor time. The picture has
  5 km per pixel, so on a 4K screen it is sharp up to about 2x zoom.
- **Finer detail when zoomed in** (optional, for Real view) — from
  about 3x zoom on a 4K screen, the part of the world on your wallpaper
  is fetched as sharp as the satellite saw it, up to 1 km per pixel. For
  North and South America, in daylight. Up to about 6x zoom it costs no
  extra download; beyond that, up to about 200 MB each time.

### Views for your phone and other devices

- **Remote tab** — choose a port, a user name and a password, and other
  devices can fetch the Earth of this moment (Real view) from this
  computer in any size. Off until you turn it on. While it is on, new
  satellite pictures are made every hour even if nobody asks, and as
  often as you chose for Real view while devices do.
- **A page for the browser** — shape (flat map or globe), the day side or
  a place of your choice, zoom and size. A quick, slightly blurry view
  follows as you drag, a small world map shows which part you get, and
  the sharp picture comes when you stop. Download it or copy its link.
- **A plain link for apps and scripts** — see
  [Fetching views](#fetching-views-from-other-devices).
- **Android wallpaper** — the app in `android/` puts the day side on your
  phone, pole to pole as high as its screen, and fetches a new picture
  every 10 to 60 minutes. The phone computes nothing and fetches only
  while you can see the wallpaper. In the app, tap the picture to look
  around on the whole screen: drag the map or spin the globe, pinch to
  zoom, move the globe up or down with two fingers, and stop for a second
  to get that view sharp. The wallpaper stays
  as it is until you tap "Use this view".
- **Made to stand the internet** — https only, nothing without the login,
  and nothing but these pictures to be had. After 5 wrong passwords an
  address is locked out for 15 minutes, twice as long every further time;
  many addresses guessing together are slowed down as one.

### Multiple monitors

- **Full multi-monitor support** with three modes: **Mirror** (the same
  map on every screen), **Stretch** (one continuous map spanning the
  whole desktop), and **Custom per-monitor** (each screen gets its own
  independent map view, zoom, and center point).
- **Screen-area preview** shows your actual monitor layout — including
  offset and diagonal arrangements — with the map area outlined in red,
  so you can see exactly how the wallpaper will land before applying it.
- **Zoom and reposition** the map on the desktop: a zoom slider (with
  number box) plus X/Y position controls, so you can frame the map how
  you like. If zooming or repositioning leaves any screen area
  uncovered, fill the gap with a **custom colour or background image**.

### Natural hazards (live data)

- **Earthquake overlay** — plot recent earthquakes from the USGS
  Earthquake Hazards Program (free, public, no account). Choose a
  **minimum magnitude** and a **time window** (past hour / day / week /
  month); quakes are drawn as circles that scale with magnitude and ramp
  in colour from yellow through orange and red to magenta as they get
  stronger, so a glance shows you where the significant activity is.
- **Hurricane / tropical-cyclone tracker** — plot active storms from
  NOAA's National Hurricane Center. Each storm is drawn as a spiral at
  its current position, coloured by category (tropical depression,
  tropical storm, Cat 1–5), labelled with its name, and — where the
  forecast geometry is available — traced along its predicted track.
  Both overlays refresh automatically and fail gracefully: if the data
  service is briefly unreachable, the last good data keeps showing and
  the wallpaper render is never held up.
- **Customisable display** — style both overlays: marker shape
  (earthquakes: circle / ring / dot / cross; hurricanes: spiral / ring /
  dot), colour (the built-in magnitude/category ramp or a single custom
  colour), and size. Earthquakes can optionally **print the magnitude
  number** next to each marker, with your own text colour and size.
  Hurricane name labels and forecast tracks can each be toggled on/off.
- **Adjustable refresh rate** — set how often (1 min – 24 h) EarthWall
  pulls fresh earthquake/hurricane data. Between scans the overlay is
  drawn from a saved local cache rather than re-downloading, so leaving
  a hazard enabled doesn't hit the network on every wallpaper refresh —
  the cached data file is only updated when the interval elapses.

### City markers

- **Searchable city database** of ~130 major cities — pick one and its
  coordinates and timezone fill in automatically. Anywhere not listed
  can still be entered manually (name / latitude / longitude / timezone).
- **Marker shapes** — dot, ring, square, diamond, or star, with a size
  multiplier per city.
- **Label placement** — choose which side of the marker the label sits
  on (right / left / above / below / auto), with pixel-level nudge
  controls for fine positioning.
- **Flexible label layout** — build the label row by row. Choose a
  preset (name + time / weather / notes; everything separate; name /
  time + weather; and a few more) or switch to Custom and tick which
  fields go on which row. Fields on the same row render side by side.
- **Per-field text styling** — the name, time, weather, and notes lines
  each get their own font family, style (Regular / Bold / Italic /
  BoldItalic), size multiplier, and colour. Available fonts are
  discovered from the system automatically.
- **Weather per city** — powered by the free Open-Meteo API (no account
  needed), cached per city and refreshed automatically. Each city with
  weather enabled shows in the Cities tab with a live status column so
  you can tell "loading…" apart from "unavailable" apart from an actual
  reading like "☀ 24°C".
- **Custom weather text** — toggle each part on or off (icon /
  temperature / condition), or rename any condition to your own
  wording ("Sunny" instead of "Clear", "Wet" instead of "Rain", etc.).
  For full control, an advanced custom format string lets you write
  arbitrary templates like `{emoji} it's {temp} and {label} outside`.
- **Notes per city** — free-text field displayed under the marker,
  wrapped and capped so it doesn't dominate the map. Handy for
  "Sarah's flat", "office hours 9-5", timezone offsets, whatever.
- **Automatic label collision avoidance** — clustered cities like
  London / Paris / Amsterdam spread their labels vertically instead of
  overlapping.

### Runs as a proper desktop app

- **System tray icon** — closing the settings window just hides it; the
  wallpaper keeps auto-updating in the background. Right-click the tray
  icon for quick actions (open settings, update now, pause, quit).
- **Start at login** — one checkbox, no manual systemd setup required.
- **Start in system tray** — optionally launch straight to the tray
  (window hidden), ideal paired with start-at-login so the wallpaper
  just updates quietly in the background from boot.
- **Applications menu entry** added automatically on first launch, so
  you can search "EarthWall" in your app launcher like any other program.
- **Crash-resilient** — an unexpected error is logged to
  `~/.config/earthwall/earthwall_crash.log` and surfaced in a dialog
  rather than silently killing the app.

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

The first launch also adds EarthWall to your applications menu, so after
that first run you can just search for "EarthWall" in your app launcher
like any other program — no terminal needed.

A tray icon appears (a little globe). The settings window opens
automatically the first time; after that, click the tray icon to
show/hide it. Use the **General** tab to turn on "Start automatically
when I log in" once you're happy with your setup.

## Adding cities

Cities tab → **Add City…** → start typing a name in the search box (e.g.
"Tokyo") and pick it from the suggestions — coordinates and timezone
fill in automatically. Pick a marker colour and hit OK. For a city not
in the built-in list, just fill in the name / latitude / longitude /
timezone fields directly (run `timedatectl list-timezones` in a terminal
if you need to look up the exact timezone name).

Each city then has its own tabs for **Marker** (shape, size),
**Placement** (label side, nudge, background), **Layout** (which fields
appear on which rows), **Text styling** (per-field font choices),
**Weather** (formatting and condition renaming), and **Notes**. Most
cities only ever need Basics — everything else is there when you want
it.

## Adding your own map

Map & View tab → **Import New Map…** → choose a day-view image (ideally
a flat, 2:1 width:height equirectangular map — the app will gently warn
you if the aspect ratio looks unusual, but won't stop you). A night map
is optional. Give it a name and hit OK — it becomes another entry in
the map list, selectable and deletable like any other (built-in maps
can't be deleted).

## Fetching views from other devices

Turn it on in the **Remote** tab ("Make one up" gives you a password
nobody can guess). On Windows, "Open the Port" there lets other devices
through Windows' own firewall, for this program and port only. Then open
one of the addresses shown there in a browser. The browser warns the first
time, because your computer made its https certificate itself. Then sign
in; the browser stays signed in for 30 days, or until you change the
password.

The link that gives a picture:

```bash
curl -k -u name:password -o earth.jpg \
  "https://your-computer:18785/view.jpg?w=1440&h=3120"
```

| Setting | Meaning |
|---|---|
| `w`, `h` | size in pixels, up to 7680 x 4320 in all |
| `shape` | `flat` (default: the map is as high as the picture) or `globe` |
| `center` | `sun` (default: the day side) or a longitude, -180 to 180 |
| `shift` | degrees the middle is moved east (negative: west), for a view that follows the sun off-centre |
| `lat` | latitude in the middle |
| `zoom` | 0.5 to 8 |
| `up` | globe only: moved up (negative: down) by this percentage of the picture's height |
| `q` | JPEG or WebP quality, 90 if not given |

`view.png` and `view.webp` work too, and `status.json` tells how old the
satellite pictures are. Ask with the `ETag` of the last answer
(`If-None-Match`) and an unchanged picture isn't sent again.

From outside your home, use a VPN, or forward the port in your router to
this computer. `-k` above skips checking who answers; the Android app does
check, by the code that the Remote tab shows.

### The Android app

Open `android/` in Android Studio, or run `gradle assembleRelease` in it
(Gradle 8.14, JDK 21), and install the APK; the browser page then offers
it for download, too. In the app, type the address,
user name and password from the Remote tab, compare the code, and tap
"Set as wallpaper". Android 13 or newer.

## Advanced / headless use (no GUI)

The original command-line tool still works standalone, useful for
servers or scripting:

```bash
python -m earthwall.cli --once --no-wallpaper --output ~/test.png
python -m earthwall.cli --interval 300   # run as a foreground daemon
```

See `python -m earthwall.cli --help` for all options. It reads and
writes the same `~/.config/earthwall/cities.json` the GUI uses, so
switching between the two is seamless.

## How it works

- `earthwall/sun.py` calculates the "subsolar point" (where the sun is
  directly overhead) using the standard NOAA solar position formulas.
- `earthwall/render.py` blends the day and night maps together across a
  soft twilight band along the terminator, optionally re-centers the map
  on a chosen longitude/latitude, layers in live clouds if enabled, and
  draws city markers with fully customisable multi-row styled labels on
  top. For multi-monitor setups it composes a single spanned image or
  per-monitor views onto a virtual-desktop canvas, honouring zoom,
  position, and void fill.
- `earthwall/monitors.py` detects the connected displays (geometry,
  position, primary), builds the virtual-desktop bounding box — handling
  offset and diagonal arrangements — and manages the per-monitor
  placement config.
- `earthwall/maps.py` manages built-in and user-imported map sets, and
  handles decoding and validating whatever image format you throw at it.
- `earthwall/clouds.py` fetches the optional live cloud layer, with
  atomic writes, thread-safe access, and a last-known-good fallback so
  clouds never randomly blink off between updates.
- `earthwall/cloudgen.py` builds that layer from NOAA's hourly GMGSI
  satellite mosaic: infrared plus visible light, each compared with a
  clear-sky picture of the same place and time of day from the last 8
  days, so snow, desert and cold ground don't show up as cloud.
- `earthwall/realview.py` makes the two pictures behind Real view, day
  and night, out of the satellites' own measurements: it takes out the
  haze and the low sun, puts the satellites together, fills what none
  of them can see, and matches the tones to photographs of the whole
  Earth. `render.py` puts the sun back in for the minute it draws. Zoomed
  in, `render.py` tells it which area is on the screen, and it can add a
  finer picture of just that area, which is laid over the world picture.
- `earthwall/remote.py` is the small https server behind the Remote tab
  (`gui_remote_tab.py`): login, lock-outs, and cutting views out of Real
  view's two pictures. `assets/remote.html` is its page. While devices ask
  for views, `realview.py` keeps making new pictures even if your own
  wallpaper shows another map. `earthwall/firewall.py` opens the port in
  Windows' firewall.
- `android/` is the phone's live wallpaper: it fetches a finished picture
  and shows it.
- `earthwall/weather.py` fetches per-city weather from Open-Meteo, with
  a per-city cache, retry backoff, and a non-blocking cached-read API
  for the GUI status column.
- `earthwall/hazards.py` fetches the optional earthquake (USGS) and
  active-hurricane (NOAA NHC) overlays, with the same disk-cache /
  last-known-good / backoff robustness as the cloud layer, so a network
  hiccup never blanks the overlay or stalls a render.
- `earthwall/fonts.py` scans the system's font directories at startup
  and provides a stable family / style lookup for label rendering,
  falling back gracefully if a chosen font isn't installed.
- `earthwall/wallpaper.py` detects your desktop environment (GNOME, KDE
  Plasma, XFCE, Cinnamon, MATE, Sway, or a generic X11 WM) and sets the
  rendered image as your wallpaper the right way for each, alternating
  between two output files for flicker-free updates. For spanned/multi-
  monitor output it selects the DE's "spanned" mode so one image
  stretches correctly across all screens.
- `earthwall/gui.py` + `earthwall/gui_main_window.py` are the PySide6
  desktop app: a system tray icon plus a settings window, with renders
  running on a background thread so the UI never freezes. A global crash
  handler logs any uncaught error to a file and shows a dialog.
- `earthwall/gui_widgets.py` provides shared custom widgets: a
  click-to-jump QSlider subclass, and a LabeledSlider that pairs that
  slider with a synced number box (used for every slider in the app).
- `earthwall/gui_display_widgets.py` provides the Displays-tab widgets:
  the screen-area layout preview (monitors + red map-area outline) and
  the draggable map-center dot picker.
- `earthwall/autostart.py` manages the XDG autostart entry (login) and
  application-menu entry (launcher), both via standard `.desktop` files
  that work across desktop environments.

## Attribution

Day and night map imagery is NASA's public-domain "Blue Marble" and
"Black Marble" (city lights) datasets. The optional live cloud layer is
built from NOAA's public-domain
[GMGSI](https://registry.opendata.aws/noaa-gmgsi/) satellite mosaic, with
the free [live-cloud-maps](https://github.com/matteason/live-cloud-maps)
project, built on public satellite data, as the alternative and backup.
Real view uses NOAA's GOES pictures, Himawari pictures of the Japan
Meteorological Agency and GK-2A pictures of the Korea Meteorological
Administration (all through
[NOAA Open Data Dissemination](https://www.noaa.gov/nodd)), modified
[EUMETSAT](https://view.eumetsat.int) Meteosat data, and VIIRS pictures
from [NASA GIBS](https://www.earthdata.nasa.gov/gibs). Its tones were
matched to photographs of [NASA EPIC](https://epic.gsfc.nasa.gov).
Weather data comes from
[Open-Meteo](https://open-meteo.com), a free weather API released under
CC BY 4.0. Earthquake data is from the U.S. Geological Survey (USGS)
Earthquake Hazards Program, and active tropical-cyclone data from NOAA's
National Hurricane Center — both public-domain U.S. government sources.
