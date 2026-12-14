"""Generate the macOS icon set from the product icon already shipped on Windows."""
from pathlib import Path

from PIL import Image, ImageOps

folder = Path("DaraOS.iconset")
folder.mkdir()
with Image.open("web/public/favicon.ico") as source:
    for size in (16, 32, 128, 256, 512):
        for scale in (1, 2):
            side = size * scale
            icon = ImageOps.pad(source.convert("RGBA"), (side, side), Image.Resampling.LANCZOS)
            suffix = "@2x" if scale == 2 else ""
            icon.save(folder / f"icon_{size}x{size}{suffix}.png")
