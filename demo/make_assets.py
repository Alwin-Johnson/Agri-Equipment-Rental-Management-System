"""Generate the demo images with Pillow: `uv run --with pillow python demo/make_assets.py`."""
import random
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

OUT = Path(__file__).parent / "assets"
FONTS = ["/usr/share/fonts/dejavu-sans-mono-fonts/DejaVuSansMono-Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf"]


def font(size):
    for path in FONTS:
        if Path(path).exists():
            return ImageFont.truetype(path, size)
    return ImageFont.load_default(size)


def meter(text, name):
    img = Image.new("RGB", (900, 600), (58, 62, 58))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((60, 90, 840, 510), 30, fill=(30, 33, 30), outline=(150, 150, 140), width=8)
    d.rounded_rectangle((120, 190, 780, 400), 14, fill=(176, 190, 160), outline=(20, 20, 20), width=6)
    d.text((450, 295), text, font=font(130), fill=(18, 24, 14), anchor="mm")
    d.text((450, 440), "HOURS", font=font(40), fill=(220, 220, 210), anchor="mm")
    img.filter(ImageFilter.GaussianBlur(0.8)).save(OUT / name, quality=90)


def field():
    rng = random.Random(7)
    img = Image.new("RGB", (1200, 800), (120, 170, 220))
    d = ImageDraw.Draw(img)
    d.rectangle((0, 330, 1200, 800), fill=(168, 140, 84))
    for i in range(18):
        y = 360 + i * 26
        d.line((0, y, 1200, y + rng.randint(-8, 8)), fill=(140, 112, 64), width=6)
    d.ellipse((930, 60, 1030, 160), fill=(255, 230, 120))
    d.text((600, 120), "FIELD (placeholder photo)", font=font(46), fill=(255, 255, 255), anchor="mm")
    img.save(OUT / "field.jpg", quality=88)


if __name__ == "__main__":
    OUT.mkdir(exist_ok=True)
    meter("1234.5", "meter-start.jpg")
    meter("1213.5", "meter-end.jpg")
    field()
    print("assets written to", OUT)
