#!/usr/bin/env python3
"""Generate Atlas PWA icons from the real ribbon-A logo.

Source: src/assets/atlas-logo.png (360x267 RGBA cutout, glow fading to
transparent at the edges). It is composited whole — never cropped — on
the manifest background #04060f, so the glow is not clipped.

Fill fractions are the placed logo width as a fraction of the square
canvas. The logo is wide and short (~1.35:1), so width is the limit:

  - any/apple-touch 0.86: home-screen tiles from other apps fill most
    of the tile; at the old 0.64 (any) / 0.72 (apple) the mark read
    small next to them. 0.86 leaves a 7% margin each side; the
    artwork's top/bottom sit ~18%/82% down the tile, well clear of
    the iOS squircle corner cut.
  - maskable 0.60: maskable safe zone is the central circle of 80%
    diameter. The placed rect's corner radius is
    0.60 * sqrt(1 + (267/360)**2) / 2 = 37% of canvas, inside the
    40% safe radius with buffer for the glow. (Old: 0.45.)
  - favicons 0.96: tab glyphs are tiny; near-full-bleed width keeps
    the ring tips just off the edge.

The 512px outputs upscale the 360px source ~1.2x; a mild unsharp
mask keeps the ribbon edges crisp. Everything else downscales.

Run: python3 scripts/make-icons.py
  (writes public/icons/*.png and public/favicon.ico)
After regenerating, bump the ?v= cache-bust in index.html,
public/manifest.webmanifest and the sw.js PRECACHE list together.
"""
from pathlib import Path

from PIL import Image, ImageFilter

WEB = Path(__file__).resolve().parent.parent
SRC = WEB / "src" / "assets" / "atlas-logo.png"
OUT = WEB / "public" / "icons"
BG = (4, 6, 15)  # #04060f — manifest theme/background colour


def render(size: int, fill: float, logo: Image.Image) -> Image.Image:
    w = round(size * fill)
    h = round(w * logo.height / logo.width)
    mark = logo.resize((w, h), Image.LANCZOS)
    if w > logo.width:  # upscaled (512s): restore a little edge bite
        mark = mark.filter(ImageFilter.UnsharpMask(2, 60, 2))
    img = Image.new("RGB", (size, size), BG)
    img.paste(mark, ((size - w) // 2, (size - h) // 2), mark)
    return img


def main() -> None:
    logo = Image.open(SRC).convert("RGBA")
    OUT.mkdir(parents=True, exist_ok=True)
    jobs = [
        ("icon-192.png", 192, 0.86),
        ("icon-512.png", 512, 0.86),
        ("maskable-512.png", 512, 0.60),
        ("apple-touch-icon.png", 180, 0.86),
        ("favicon-32.png", 32, 0.96),
        ("favicon-16.png", 16, 0.96),
    ]
    for name, size, fill in jobs:
        render(size, fill, logo).save(OUT / name, optimize=True)
        print(name, size, fill)
    # Multi-size .ico for Safari tabs (16/32/48), same near-full bleed.
    ico = render(48, 0.96, logo)
    ico.save(WEB / "public" / "favicon.ico",
             sizes=[(16, 16), (32, 32), (48, 48)])
    print("favicon.ico 16/32/48 0.96")


if __name__ == "__main__":
    main()
