"""
make_icon.py - generates assets/jxr2jpg.ico

Draws the application icon procedurally with Pillow (no binary asset checked in)
and writes a multi-resolution Windows .ico containing 16, 24, 32, 48, 64, 128 and
256 px frames.

Design: an NVIDIA-green rounded square with the letters "JXR" knocked out in black.

Usage:
    python make_icon.py

Requires:
    Pillow
"""

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

# NVIDIA brand green, RGB (118, 185, 0)
GREEN = (118, 185, 0, 255)
INK = (0, 0, 0, 255)

MASTER = 1024          # supersampled drawing canvas
OUT_SIZE = 256         # largest frame written to the .ico
ICO_SIZES = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]

OUT_PATH = Path(__file__).parent / "assets" / "jxr2jpg.ico"


def _load_font(size: int):
    """
    Pick a heavy sans-serif available on Windows, falling back to a scaled bitmap
    font if none of the usual files can be opened.
    """
    candidates = [
        r"C:\Windows\Fonts\segoeuib.ttf",
        r"C:\Windows\Fonts\arialbd.ttf",
        r"C:\Windows\Fonts\seguisb.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    ]
    for path in candidates:
        try:
            return ImageFont.truetype(path, size)
        except (OSError, IOError):
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:          # older Pillow: load_default() takes no size
        return ImageFont.load_default()


def draw_icon() -> Image.Image:
    """Green rounded square with JXR knocked out in black, optically centred."""
    img = Image.new("RGBA", (MASTER, MASTER), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    pad = MASTER * 0.055
    d.rounded_rectangle(
        [pad, pad, MASTER - pad, MASTER - pad],
        radius=int(MASTER * 0.20),
        fill=GREEN,
    )

    text = "JXR"
    # Start large and shrink until the wordmark fits inside the square with margin,
    # so the lettering reads well at 16 px as well as 256 px.
    target_w = MASTER * 0.72
    size = int(MASTER * 0.42)
    font = _load_font(size)
    while size > 8:
        box = d.textbbox((0, 0), text, font=font)
        if (box[2] - box[0]) <= target_w:
            break
        size -= 4
        font = _load_font(size)

    box = d.textbbox((0, 0), text, font=font)
    tw, th = box[2] - box[0], box[3] - box[1]
    x = (MASTER - tw) / 2 - box[0]
    y = (MASTER - th) / 2 - box[1]
    d.text((x, y), text, font=font, fill=INK)

    return img


def main() -> None:
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)

    master = draw_icon()
    base = master.resize((OUT_SIZE, OUT_SIZE), Image.Resampling.LANCZOS)
    base.save(OUT_PATH, format="ICO", sizes=ICO_SIZES)

    print(f"Wrote {OUT_PATH} ({OUT_PATH.stat().st_size} bytes)")
    print(f"Frames: {', '.join(str(w) for w, _ in ICO_SIZES)}")


if __name__ == "__main__":
    main()