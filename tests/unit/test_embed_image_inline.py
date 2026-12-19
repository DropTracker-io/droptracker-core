"""A group's "Large image URL" shows the screenshot inside the embed (suggestion #289).

``replace_placeholders`` used to blank every template image, so a group that
set it to ``{image_url}`` still got the screenshot posted above the embed.
Now the image is filled, and the send points it at the uploaded file
(``attachment://name``) so Discord shows it once, inside the embed.

Loaded from file paths because conftest stubs ``interactions`` and the
``services`` package.
"""

import importlib.util
import io
import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from utils.format import embed_image_to_attachment, fill_image_url, replace_placeholders

for _name in ("services.contribution_notifications", "services.event_notifications"):
    if _name not in sys.modules:
        sys.modules[_name] = MagicMock()

_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_spec = importlib.util.spec_from_file_location(
    "_notification_embed_image_under_test",
    os.path.join(_REPO, "services", "notification_service.py"))
ns = importlib.util.module_from_spec(_spec)
sys.modules["_notification_embed_image_under_test"] = ns
_spec.loader.exec_module(ns)

SHOT = "https://cdn.droptracker.io/dt_img/user-upload/1/drop/Yama/abc123.jpg"


class _Image:
    def __init__(self, url):
        self.url = url


class _Embed:
    """Only what replace_placeholders and the send touch."""

    def __init__(self, image=None):
        self.title = "A new drop!"
        self.url = None
        self.description = None
        self.footer = None
        self.fields = []
        self.thumbnail = None
        self.image = _Image(image) if image else None


class File:
    def __init__(self, file, file_name=None):
        self.file = file
        self.file_name = file_name


class Channel:
    def __init__(self):
        self.id = 1
        self.sent = []

    async def send(self, *args, **kwargs):
        self.sent.append(kwargs)
        return SimpleNamespace(id=1, created_at=None)


# ── replace_placeholders ──────────────────────────────────────────────────────

def test_screenshot_image_is_filled_not_dropped():
    out = replace_placeholders(_Embed("{image_url}"), {"{image_url}": SHOT})
    assert out.image.url == SHOT


def test_no_screenshot_means_no_image():
    out = replace_placeholders(_Embed("{image_url}"), {"{image_url}": ""})
    assert out.image is None


def test_unknown_token_means_no_image():
    out = replace_placeholders(_Embed("{lootboard_image_url}"), {"{image_url}": SHOT})
    assert out.image is None


def test_video_is_not_an_embed_image():
    out = replace_placeholders(_Embed("{video_url}"),
                               {"{video_url}": "https://cdn.droptracker.io/v/clip.mp4"})
    assert out.image is None


def test_static_banner_is_kept():
    banner = "https://example.com/banner.png"
    assert replace_placeholders(_Embed(banner), {}).image.url == banner


def test_fill_image_url_rejects_other_schemes():
    assert fill_image_url("{image_url}", {"{image_url}": "file:///etc/passwd"}) == ""


# ── embed_image_to_attachment ─────────────────────────────────────────────────

def test_matching_upload_is_referenced():
    embed = _Embed(SHOT)
    assert embed_image_to_attachment(embed, ["abc123.jpg"])
    assert embed.image.url == "attachment://abc123.jpg"


def test_signed_cdn_link_read_back_from_discord_is_matched():
    embed = _Embed("https://cdn.discordapp.com/attachments/1/2/abc123.jpg?ex=1&is=2&hm=3")
    assert embed_image_to_attachment(embed, ["abc123.jpg"])
    assert embed.image.url == "attachment://abc123.jpg"


def test_other_images_are_left_alone():
    embed = _Embed("https://example.com/banner.png")
    assert not embed_image_to_attachment(embed, ["abc123.jpg"])
    assert embed.image.url == "https://example.com/banner.png"


def test_no_image_or_no_embed_is_fine():
    assert not embed_image_to_attachment(_Embed(), ["abc123.jpg"])
    assert not embed_image_to_attachment(None, ["abc123.jpg"])


# ── the send ──────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_send_shows_the_screenshot_inside_the_embed():
    service = ns.NotificationService(MagicMock(), MagicMock())
    channel = Channel()
    embed = _Embed(SHOT)
    upload = File(io.BytesIO(b"jpg"), file_name="abc123.jpg")
    await service._send(channel, "line", embed=embed, files=upload)
    assert channel.sent[0]["embed"].image.url == "attachment://abc123.jpg"
    assert channel.sent[0]["files"] is upload


@pytest.mark.asyncio
async def test_send_without_template_image_is_unchanged():
    service = ns.NotificationService(MagicMock(), MagicMock())
    channel = Channel()
    embed = _Embed()
    await service._send(channel, "line", embed=embed,
                        files=File(io.BytesIO(b"jpg"), file_name="abc123.jpg"))
    assert channel.sent[0]["embed"].image is None
