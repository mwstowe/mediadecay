"""Render the "Leaving Soon" bar onto a poster image."""
from PIL import Image, ImageDraw, ImageFont

TEXT = "LEAVING SOON"
BAR_COLOR = (178, 24, 24, 235)
TEXT_COLOR = (255, 255, 255, 255)


def render_banner(src_path: str, dst_path: str, text: str = TEXT) -> None:
    """Write a copy of the poster at `src_path` to `dst_path` (JPEG) with a bar
    along the bottom edge carrying `text`. The source file is never modified."""
    with Image.open(src_path) as src:
        img = src.convert("RGBA")
    width, height = img.size
    bar_h = max(int(height * 0.11), 24)

    bar = Image.new("RGBA", img.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(bar)
    draw.rectangle([0, height - bar_h, width, height], fill=BAR_COLOR)
    img = Image.alpha_composite(img, bar)

    # Largest font that fits within the bar height and 90% of the width.
    size = max(int(bar_h * 0.6), 8)
    font = ImageFont.load_default(size)
    while size > 8:
        left, top, right, bottom = font.getbbox(text)
        if right - left <= width * 0.9 and bottom - top <= bar_h * 0.7:
            break
        size -= 2
        font = ImageFont.load_default(size)

    draw = ImageDraw.Draw(img)
    left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
    x = (width - (right - left)) / 2 - left
    y = height - bar_h + (bar_h - (bottom - top)) / 2 - top
    draw.text((x, y), text, font=font, fill=TEXT_COLOR)

    img.convert("RGB").save(dst_path, "JPEG", quality=92)
