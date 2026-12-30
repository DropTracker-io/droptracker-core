"""Drawn banners for a Skill/Boss of the Week (suggestion #312): the boss or
skill beside its name on a plain backdrop, or dropped into a clan's own picture.

Pure drawing: the caller finds the pictures (services/race_banner_art) and
stores the result. Same 5:2 size as an uploaded banner (utils/event_banner)."""
from __future__ import annotations

import io
import random
from typing import Optional, Sequence

W, H = 1600, 640
MARGIN = 80
SIDES = ("left", "right", "center")
#: (top, bottom, glow) per look. Dark enough for the light lettering on any.
LOOKS = (
    ((8, 74, 42), (22, 38, 62), (46, 160, 100)),    # swamp
    ((84, 22, 20), (26, 18, 34), (196, 82, 46)),    # lava
    ((24, 40, 92), (14, 20, 44), (70, 128, 206)),   # ice
    ((62, 30, 88), (22, 16, 42), (150, 92, 206)),   # void
    ((92, 62, 18), (34, 24, 18), (212, 158, 62)),   # gold
    ((14, 70, 76), (14, 28, 40), (52, 164, 168)),   # deep water
)
KICKER_COLOR, NAME_COLOR, SHADOW = (238, 208, 122), (246, 241, 222), (6, 8, 10)
_FONTS = ("/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf",
          "DejaVuSerif-Bold.ttf", "static/assets/fonts/runescape_uf.ttf")


def pick_variant(last: Optional[str] = None, rng: Optional[random.Random] = None) -> str:
    """A look and a side, like ``"right-2"``. Never the same look as ``last``,
    so asking again always gives something new; the side changes now and then."""
    rng = rng or random.Random()
    previous = parse_variant(last)
    looks = [i for i in range(len(LOOKS)) if previous is None or i != previous[1]]
    return f"{rng.choice(('right', 'right', 'left'))}-{rng.choice(looks)}"


def parse_variant(value) -> Optional[tuple]:
    side, _, look = str(value or "").partition("-")
    if side not in ("left", "right") or not look.isdigit() or int(look) >= len(LOOKS):
        return None
    return side, int(look)


def _font(size: int):
    from PIL import ImageFont

    for path in _FONTS:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default(size)


def _backdrop(look: int, glow_x: int):
    from PIL import Image, ImageChops, ImageDraw, ImageFilter

    top, bottom, glow = LOOKS[look]
    column = Image.new("RGB", (1, H))
    for y in range(H):
        f = y / (H - 1)
        column.putpixel((0, y), tuple(round(a + (b - a) * f) for a, b in zip(top, bottom)))
    base = column.resize((W, H))
    # Drawn small and scaled up: a wide blur at full size is slow.
    light = Image.new("L", (W // 8, H // 8), 0)
    cx, cy, r = glow_x // 8, H // 16, 50
    ImageDraw.Draw(light).ellipse((cx - r, cy - r, cx + r, cy + r), fill=170)
    light = light.filter(ImageFilter.GaussianBlur(16)).resize((W, H), Image.BICUBIC)
    base = Image.composite(Image.new("RGB", (W, H), glow), base, light)
    edge = Image.new("L", (W // 8, H // 8), 0)
    ImageDraw.Draw(edge).rectangle((6, 6, W // 8 - 7, H // 8 - 7), fill=255)
    edge = edge.filter(ImageFilter.GaussianBlur(9)).resize((W, H), Image.BICUBIC)
    return ImageChops.multiply(base, Image.merge("RGB", [edge.point(lambda v: 130 + v * 125 // 255)] * 3))


def _open(raw: bytes):
    from PIL import Image

    im = Image.open(io.BytesIO(raw)).convert("RGBA")
    box = im.getchannel("A").getbbox()
    return im.crop(box) if box else None


def _place(canvas, pictures: Sequence[bytes], center: int, width: int) -> None:
    """Draw the boss(es) or the skill's icon, standing in a row around
    ``center`` within ``width``, each with a soft shadow."""
    from PIL import Image, ImageFilter

    opened = [im for im in (_open(p) for p in pictures[:3]) if im is not None]
    if not opened:
        return
    slot = width // len(opened)
    for i, im in enumerate(opened):
        pixel_art = max(im.size) <= 80  # a skill icon: keep its pixels square
        limit = 400 if pixel_art else H - 70
        scale = min((slot + (60 if len(opened) > 1 else 0)) / im.width, limit / im.height)
        if pixel_art:
            scale = max(1, int(scale))
        size = (max(1, round(im.width * scale)), max(1, round(im.height * scale)))
        im = im.resize(size, Image.NEAREST if pixel_art else Image.LANCZOS)
        x = center - width // 2 + slot * i + (slot - size[0]) // 2
        y = (H - size[1]) // 2
        pad = 40
        shade = Image.new("L", (size[0] + pad * 2, size[1] + pad * 2), 0)
        shade.paste(im.getchannel("A").point(lambda v: v * 150 // 255), (pad, pad))
        shade = shade.filter(ImageFilter.GaussianBlur(14))
        canvas.paste(SHADOW, (x - pad + 10, y - pad + 14), shade)
        canvas.paste(im, (x, y), im)


def _wrap(draw, text: str, width: int) -> tuple:
    """The biggest lettering that fits ``width`` in at most two lines."""
    words = text.split()
    for size in range(170, 55, -6):
        font = _font(size)
        if draw.textlength(text, font=font) <= width:
            return font, [text], size
        if size <= 128 and len(words) > 1:
            cut = min(range(1, len(words)), key=lambda i: max(
                draw.textlength(" ".join(words[:i]), font=font),
                draw.textlength(" ".join(words[i:]), font=font)))
            lines = [" ".join(words[:cut]), " ".join(words[cut:])]
            if all(draw.textlength(line, font=font) <= width for line in lines):
                return font, lines, size
    return _font(56), [text], 56


def _letter(canvas, kicker: str, name: str, left: int, width: int, *, outline: bool) -> None:
    from PIL import ImageDraw

    draw = ImageDraw.Draw(canvas)
    font, lines, size = _wrap(draw, name.upper(), width)
    small = _font(52)
    step = round(size * 1.12)
    y = (H - (78 + step * len(lines))) // 2
    # A clan's own picture can be any colour behind the text: outline it there.
    stroke = {"stroke_width": 5, "stroke_fill": SHADOW} if outline else {}
    for text, f, color, dy in ((kicker.upper(), small, KICKER_COLOR, 0),
                               *((line, font, NAME_COLOR, 78 + step * i) for i, line in enumerate(lines))):
        draw.text((left + 5, y + dy + 5), text, font=f, fill=SHADOW)
        draw.text((left, y + dy), text, font=f, fill=color, **stroke)


def _jpeg(im) -> bytes:
    out = io.BytesIO()
    im.convert("RGB").save(out, "JPEG", quality=90, optimize=True)
    return out.getvalue()


def draw_banner(kicker: str, name: str, pictures: Sequence[bytes], variant: str) -> bytes:
    side, look = parse_variant(variant) or ("right", 0)
    art_w = 640
    center = W - MARGIN - art_w // 2 if side == "right" else MARGIN + art_w // 2
    canvas = _backdrop(look, center)
    _place(canvas, pictures, center, art_w)
    left = MARGIN + 10 if side == "right" else MARGIN + art_w + 50
    _letter(canvas, kicker, name, left, W - MARGIN * 2 - art_w - 60, outline=False)
    return _jpeg(canvas)


def fill_template(background: bytes, kicker: str, name: str, pictures: Sequence[bytes],
                  side: str, show_name: bool) -> bytes:
    """A clan's own banner with the boss put on ``side``, and its name on the
    other half when asked for."""
    from PIL import Image

    canvas = Image.open(io.BytesIO(background)).convert("RGB").resize((W, H), Image.LANCZOS)
    side = side if side in SIDES else "right"
    art_w = 640
    center = {"left": MARGIN + art_w // 2, "right": W - MARGIN - art_w // 2, "center": W // 2}[side]
    _place(canvas, pictures, center, art_w)
    if show_name and side != "center":
        left = MARGIN + 10 if side == "right" else MARGIN + art_w + 50
        _letter(canvas, kicker, name, left, W - MARGIN * 2 - art_w - 60, outline=True)
    return _jpeg(canvas)
