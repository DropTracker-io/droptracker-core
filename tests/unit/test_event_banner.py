"""Event banners, the emoji list and the "no Discord event" choice (suggestion #312)."""
import importlib.util
import io
import os
from types import SimpleNamespace

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(_ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


banner = _load("_event_banner_ut", "utils/event_banner.py")
sched = _load("_sched_banner_ut", "services/event_scheduled_events.py")
cache = _load("_channel_cache_banner_ut", "services/channel_cache.py")


def _png(w, h, mode="RGB", fmt="PNG"):
    from PIL import Image

    buf = io.BytesIO()
    Image.new(mode, (w, h)).save(buf, fmt)
    return buf.getvalue()


@pytest.mark.parametrize("size,expected", [
    ((800, 320), (800, 320)), ((1000, 1000), (1000, 400)),
    ((3000, 320), (800, 320)), ((4000, 2000), (1600, 640))])
def test_every_picture_ends_up_five_by_two(size, expected):
    from PIL import Image

    im = Image.open(io.BytesIO(banner.make_banner(_png(*size, mode="RGBA"))))
    assert (im.size, im.format, im.mode) == (expected, "JPEG", "RGB")


@pytest.mark.parametrize("raw", [b"", b"<svg/>", _png(200, 100), _png(800, 320, fmt="GIF")])
def test_unusable_pictures_say_why(raw):
    with pytest.raises(banner.BannerError):
        banner.make_banner(raw)


def test_a_long_description_never_ends_in_half_an_emoji():
    text = "x" * 990 + "<:zulrah:123456789>"
    assert sched.discord_description(text) == "x" * 990
    assert sched.discord_description("short <:a:1>") == "short <:a:1>"
    assert len(sched.discord_description("y" * 2000)) == 1000


@pytest.mark.parametrize("status", ["draft", "active"])
def test_no_discord_event_when_the_organiser_opts_out(status):
    ev = SimpleNamespace(status=status, discord_guild_id="7", discord_event_policy="none",
                         hide_until_start=False, starts_at=None)
    assert sched.desired_guild_ids(ev, ["8"]) == set()
    assert sched.guild_sync_plan(set(), {"7": "synced"})["retire"] == ["7"]


def test_emoji_list_skips_ones_discord_disabled():
    raw = [{"id": 2, "name": "zulrah"}, {"id": 1, "name": "Bandos", "animated": True},
           {"id": 3, "name": "gone", "available": False}, {"id": 4}]
    assert cache.shape_emoji_cache(raw) == [
        {"id": "1", "name": "Bandos", "animated": True},
        {"id": "2", "name": "zulrah", "animated": False}]
