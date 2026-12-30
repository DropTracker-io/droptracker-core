"""Turning an uploaded picture into an event banner (suggestion #312).

One size for both places it shows: 5:2, which is what Discord crops a scheduled
event's cover to (800x320 minimum). Whatever is uploaded is cropped to the
middle, scaled down if larger, and stored as a JPEG."""
from __future__ import annotations

import io

RATIO = (5, 2)
MIN_WIDTH = 400
MAX_WIDTH = 1600
MAX_BYTES = 8 * 1024 * 1024
MAX_PIXELS = 40_000_000
FORMATS = ("PNG", "JPEG", "WEBP")
BACKDROP = (24, 20, 16)


class BannerError(ValueError):
    """Why a picture can't be used, worded for the person uploading it."""


def crop_box(width: int, height: int) -> tuple:
    """The centred 5:2 part of a ``width`` x ``height`` picture."""
    rw, rh = RATIO
    if width * rh > height * rw:  # too wide: trim the sides
        w = height * rw // rh
        left = (width - w) // 2
        return left, 0, left + w, height
    h = width * rh // rw
    top = (height - h) // 2
    return 0, top, width, top + h


def make_banner(raw: bytes) -> bytes:
    from PIL import Image, ImageOps, UnidentifiedImageError

    if not raw:
        raise BannerError("The picture was empty.")
    if len(raw) > MAX_BYTES:
        raise BannerError("The picture is too large (8 MB at most).")
    try:
        im = Image.open(io.BytesIO(raw))
        if im.format not in FORMATS:
            raise BannerError("Upload a PNG, JPEG or WebP picture.")
        if im.width * im.height > MAX_PIXELS:
            raise BannerError("The picture has too many pixels. Make it smaller first.")
        im = ImageOps.exif_transpose(im)
        im.load()
    except BannerError:
        raise
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        raise BannerError("Upload a PNG, JPEG or WebP picture.")
    im = im.crop(crop_box(im.width, im.height))
    if im.width < MIN_WIDTH:
        raise BannerError("The picture is too small. Use at least 800 by 320 pixels.")
    if im.width > MAX_WIDTH:
        im = im.resize((MAX_WIDTH, MAX_WIDTH * RATIO[1] // RATIO[0]), Image.LANCZOS)
    if im.mode in ("RGBA", "LA", "P"):
        rgba = im.convert("RGBA")
        flat = Image.new("RGB", rgba.size, BACKDROP)
        flat.paste(rgba, mask=rgba.getchannel("A"))
        im = flat
    out = io.BytesIO()
    im.convert("RGB").save(out, "JPEG", quality=88, optimize=True)
    return out.getvalue()
