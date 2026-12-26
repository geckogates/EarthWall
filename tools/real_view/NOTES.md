# Real view: findings and traps (2026-12-26)

The app's part is `earthwall/realview.py` (its docstring says what comes from where). This folder holds what it was worked out
with: `real_view_prototype.py`, `epicfit.py`, `fit2.py`, `geo.py`, `rng.py` (first still and first comparison with photographs;
the two fits carry the mistake below) and `cloudgen_live.py` (2 km clouds painted on the normal maps: worked, 232 s and 1.1 GB of
memory, but low cloud came out as flat grey veils; dropped, because Real view shows the clouds themselves).

## Traps

- **GOES, Himawari and GK-2A reflectance already contains the sun's height** (albedo x cosine). Multiplying by it again gave a flat
  blue-grey stripe near sunrise and wrong colours. Meteosat's and VIIRS's finished pictures don't contain it.
- A plain factor and offset between satellite and photograph makes the sea purple. `_PHOTO` is a curve per colour, from six EPIC
  photographs of 2026-12-23 (02:23, 06:43, 08:53, 11:03, 15:23, 17:33Z).
  Six more (October to December, `compare_epic.py`) showed it too dark in the dark tones by about 8 of 255 on every day. Corrected
  for 70 % of that (the full correction overshoots on days it wasn't fitted on): 10.1 -> 8.6 typically apart on unseen days.
- Himawari's and GK-2A's real red is 400-500 MB per picture. It is worked out instead (`_MIX`): 2-4 of 255 off on land and sea,
  about 10 in the worst 1 %. Their "green" is bluer than the eye's: used as it is, Australia came out maroon; GOES's recipe for green
  (.45 red + .45 blue + .10 infrared) made it olive. `_RED_SOIL` on top of that recipe matches the photographs (Australian desert 2.2 and 5.6
  of 255 apart on two unseen days, 2026-12-08 and 2026-11-20). Cloud is white: there red = green x `_WHITE_RED`.
- **The sun's reflection in the sea** looks like cloud. It has to be replaced by sea after the colours are made: subtracting it from
  the bands leaves brown patches. NOAA's hourly mosaic has it too (`cloudgen._sea_glare`), once for each satellite, with hard edges.
- Clouds in the direction of a low sun measure 2-3 times too bright (`dazzle` in `_ground_light`).
- In winter VIIRS's day pictures stop near 57 degrees, with a poor last bit: `_past_the_edge` carries the ground on. That line was
  visible across Europe when Meteosat failed.
- EUMETSAT's server cuts big requests off, is slow (1-2 minutes, nearly all waiting) and now and then answers with an XML complaint.
  The last picture (up to 3 h old) is used then, else VIIRS ground under infrared clouds.
- EUMETSAT's picture gets darker before sunrise and then stops: `dawn` in `_light` fades it out earlier than the others.
- Subtracting too little or too much of the sun's reflection: the wind (how wide it is) is measured once per satellite on the world
  picture; a close-up must use that number (`winds` in meta.json), or its sea has another tone.
- City lights are a low quantile of 8 nights, or aurora shows up as lights. Both VIIRS satellites need their own file names.
- `import earthwall.render` gives the function of that name; use `importlib.import_module`.

## Cost of one set

About 220 MB, 2.5-4 minutes, 1-2 minutes of processor time (the first ever, or the first of a new hour or day, more).

## Comparing with photographs

`python tools/real_view/compare_epic.py OUT 2026-12-20:03 2026-12-12:18` rebuilds those hours from the archives (all satellites go
back at least to October) and compares them with NASA's EPIC photo of the same minute: pictures side by side, average colours per
kind of surface, `epic.csv`, and the numbers per pixel in `OUT/work`. About 4 minutes per photo. Not the app's folder.

## How far one can zoom in

8192 x 4096 = 5 km per pixel (23 pixels per degree): sharp up to about 2x on a 4K screen. The satellites see 0.5-1 km (GOES), 1-2 km
(the others).

Option `real_view_detail` (2026-12-26): a finer picture of the area on screen, from 30 pixels per degree up (2.8x on 4K, 5.5x on 1080p).
- Up to 64 pixels per degree (6x on 4K) from the 2 km files that the world picture needs anyway: no extra download, 30 s. At 4x the
  1 km files looked only slightly sharper and cost 360 MB.
- Beyond that from GOES's 1 km files (red 0.5 km, averaged): 8x on 4K = 195 MB, 70 s, 28 s of processor time, 1.3 GB of memory.
  Reading in strips without keeping the file parts downloaded everything about twice.
- Moving to another area starts only the close-up, from the same scans as the world picture; no redraw comes from it.
- Not done: Himawari and GK-2A (2 km would be free there too; 0.5 km red is 400-500 MB) and Meteosat (its server is slow).

Test scripts: `draw_view.py` (one zoomed view, separate cache) and `close_up_only.py` (one close-up, measured). Usage is at their top.

## State (2026-12-26) and what is next

Done and tested on Windows in a hidden window: Real view, "Finer detail when zoomed in" (off by default, Americas), "Save Image"
(4K / 8K, with or without labels). Not tested on Linux.

**Next: are mountain shadows visible near dawn or dusk?** Not tried yet. What to know before starting:

- They should be in the data. A 5 km high mountain throws a shadow of about 57 km with the sun 5 degrees up, 19 km at 15 degrees:
  many pixels even in the 5 km picture, and the close-up has 1 km. `_ground_light` takes the sun's height out as if the ground were
  flat, so a shadow stays dark in `day.jpg`.
- What may hide them: the haze sum is cut back at low sun (`low` in `_ground_light`); low-sun clouds are pulled to grey (`_light`);
  below a sun height (sine) of 0.03, about 1.7 degrees, the satellite's picture is faded out for VIIRS ground, which has no such
  shadows; `render.py` darkens everything there anyway. The shadows are those of the scan, 10-40 minutes old, not of the redraw.
- Where: the Andes (GOES-19) and the Rockies, Sierra Nevada and Cascades (GOES-18 / -19), where the close-up works. Not the Himalaya:
  5 km only. Pick a clear day; snow makes shadows stand out.
- Any past hour can be used, no need to wait for dawn: `_goes(sector, when)` reads the archive (back to October at least), and
  `compare_epic.py` shows how to build a past moment. `close_up_only.py` needs a world picture of the same hour in its cache.
- Look at the raw red band (0.5 km) of the area first: if the shadows aren't in there, nothing in the app will show them.
- If they are there but faint: that is a question of `low`, the 0.03 limit and the tone curve. Judge changes with `compare_epic.py`.
