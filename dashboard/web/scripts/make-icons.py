#!/usr/bin/env python3
"""Generate Atlas PWA icons: ember-orange geometric 'A' on matte black.

No brand raster exists (the in-app mark is a CSS square with an 'A'), so
this draws the same idea geometrically: two thick A-frame strokes and a
crossbar, accent #c9712e on --bg #050303. Supersampled, then downscaled.

Run: python3 scripts/make-icons.py   (writes public/icons/*.png)
"""
from pathlib import Path

from PIL import Image, ImageDraw

BG = (5, 3, 3)          # --bg #050303
ACCENT = (201, 113, 46)  # --accent #c9712e
SS = 4                   # supersample factor
OUT = Path(__file__).resolve().parent.parent / "public" / "icons"


def draw(size: int, mark_scale: float) -> Image.Image:
    """mark_scale = fraction of the canvas the A-frame spans (maskable
    icons keep the mark inside the central 80% safe zone)."""
    s = size * SS
    img = Image.new("RGB", (s, s), BG)
    d = ImageDraw.Draw(img)
    span = s * mark_scale
    x0, x1 = (s - span) / 2, (s + span) / 2
    apex_y, base_y = (s - span) / 2, (s + span) / 2
    apex_x = s / 2
    stroke = span * 0.16
    # A-frame legs (round caps via end circles).
    for foot_x in (x0, x1):
        d.line([(apex_x, apex_y), (foot_x, base_y)], fill=ACCENT, width=int(stroke))
        for cx, cy in ((apex_x, apex_y), (foot_x, base_y)):
            r = stroke / 2
            d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=ACCENT)
    # Crossbar, punched out of the legs in background colour with an
    # ember core: reads as a horizon line through the A.
    bar_y = apex_y + span * 0.68
    # x-extent of the legs at bar_y
    t = (bar_y - apex_y) / span
    lx, rx = apex_x - t * span / 2, apex_x + t * span / 2
    d.line([(lx, bar_y), (rx, bar_y)], fill=BG, width=int(stroke * 0.72))
    d.line([(lx, bar_y), (rx, bar_y)], fill=ACCENT, width=int(stroke * 0.30))
    return img.resize((size, size), Image.LANCZOS)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    jobs = [
        ("icon-192.png", 192, 0.62),
        ("icon-512.png", 512, 0.62),
        ("maskable-512.png", 512, 0.46),   # inside maskable safe zone
        ("apple-touch-icon.png", 180, 0.62),
        ("favicon-32.png", 32, 0.72),
    ]
    for name, size, scale in jobs:
        draw(size, scale).save(OUT / name, optimize=True)
        print(name, size)


if __name__ == "__main__":
    main()
