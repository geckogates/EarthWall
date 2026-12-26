"""
Regenerates assets/land_mask.png (white = land, black = water), used by
earthwall/cloudgen.py and realview.py. Water is what is dark blue in NASA's July Blue Marble
(the least snow and sea ice of the bundled months).

    python tools/gen_land_mask.py
"""
from pathlib import Path

import numpy as np
from PIL import Image, ImageFilter

ROOT = Path(__file__).resolve().parent.parent
Image.MAX_IMAGE_PIXELS = None

with Image.open(ROOT / "assets/maps/blue_marble_july/day.jpg") as im:
    rgb = np.asarray(im.convert("RGB").resize((8192, 4096), Image.BOX)).astype(int)
r, g, b = rgb[..., 0], rgb[..., 1], rgb[..., 2]
water = (b > r * 1.25 + 4) & (b >= g) & (r < 110)
mask = Image.fromarray(np.where(water, 0, 255).astype(np.uint8))
mask = mask.filter(ImageFilter.MedianFilter(5))
mask.convert("1", dither=Image.Dither.NONE).save(ROOT / "assets/land_mask.png", optimize=True)
print("land share", round(float((np.asarray(mask) > 0).mean()), 3))
