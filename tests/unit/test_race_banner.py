"""Drawn race banners (suggestion #312)."""
import io
import random

import pytest

from utils import race_banner as rb

Image = pytest.importorskip("PIL.Image")


def _png(size, color=(200, 40, 40, 255)):
    im = Image.new("RGBA", (size[0] + 20, size[1] + 20), (0, 0, 0, 0))
    im.paste(color, (10, 10, 10 + size[0], 10 + size[1]))
    out = io.BytesIO()
    im.save(out, "PNG")
    return out.getvalue()


def _reddish(im, box):
    part = im.crop(box).resize((40, 16)).convert("RGB")
    return sum(1 for r, g, b in part.getdata() if r > 150 and g < 90 and b < 90)


def test_asking_again_never_repeats_the_look():
    rng = random.Random(1)
    last = None
    sides = set()
    for _ in range(200):
        new = rb.pick_variant(last, rng)
        assert last is None or new.split("-")[1] != last.split("-")[1]
        sides.add(new.split("-")[0])
        last = new
    assert sides == {"left", "right"}


@pytest.mark.parametrize("bad", [None, "", "right", "up-1", "right-99", "right-x", 5])
def test_an_unknown_variant_is_ignored(bad):
    assert rb.parse_variant(bad) is None
    assert rb.parse_variant(rb.pick_variant(bad)) is not None


@pytest.mark.parametrize("side", ["left", "right"])
def test_the_boss_stands_on_the_chosen_side(side):
    im = Image.open(io.BytesIO(rb.draw_banner("Boss of the Week", "Zulrah", [_png((280, 300))], f"{side}-2")))
    assert im.size == (rb.W, rb.H) and im.format == "JPEG"
    left, right = _reddish(im, (0, 0, 800, 640)), _reddish(im, (800, 0, 1600, 640))
    assert (left > right * 3) if side == "left" else (right > left * 3)


@pytest.mark.parametrize("name,pictures", [
    ("Chambers of Xeric Challenge Mode & Theatre of Blood: Hard Mode", 2), ("4 bosses", 5),
    ("Averyveryveryverylongsinglewordname", 1), ("Fishing", 0)])
def test_long_names_many_bosses_and_no_picture_still_draw(name, pictures):
    out = rb.draw_banner("Boss of the Week", name, [_png((280, 120))] * pictures, "right-0")
    assert Image.open(io.BytesIO(out)).size == (rb.W, rb.H)


def test_a_clans_picture_stays_behind_the_boss():
    back = io.BytesIO()
    Image.new("RGB", (1600, 640), (0, 0, 220)).save(back, "JPEG", quality=95)
    out = rb.fill_template(back.getvalue(), "Boss of the Week", "Zulrah", [_png((280, 300))], "left", False)
    im = Image.open(io.BytesIO(out)).convert("RGB")
    assert _reddish(im, (0, 0, 800, 640)) > 50 and _reddish(im, (800, 0, 1600, 640)) == 0
    r, g, b = im.getpixel((1500, 60))
    assert b > 180 and r < 60  # untouched, and no lettering was asked for
