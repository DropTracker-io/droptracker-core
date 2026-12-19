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


# ── the stored template (db/ops.get_group_embed) ──────────────────────────────
# The tests above start from an embed that already has an image. The real one
# is built from the group's saved template, and the loader never copied the
# image column, so the fix above did nothing in production (#289 follow-up).

def _load_real_ops():
    spec = importlib.util.spec_from_file_location(
        "_ops_embed_image_under_test", os.path.join(_REPO, "db", "ops.py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules["_ops_embed_image_under_test"] = module
    spec.loader.exec_module(module)
    return module


class _TemplateEmbed(_Embed):
    """interactions is stubbed here: just the builder calls the loader makes."""

    def __init__(self, title=None, url=None, description=None, color=None):
        super().__init__()
        self.title, self.url, self.description = title, url, description

    def set_thumbnail(self, url):
        self.thumbnail = _Image(url) if url else None

    def set_image(self, url):
        self.image = _Image(url)

    def set_footer(self, footer):
        self.footer = None  # the global footer has no placeholders

    def add_field(self, name, value, inline=False):
        self.fields.append((name, value, inline))


def _ops_with_template(image):
    ops = _load_real_ops()
    stored = MagicMock(
        group_id=463, embed_id=7, title="{player_name} received a drop", url=None,
        description="desc", color="#ff0095", timestamp=False,
        thumbnail="https://www.droptracker.io/img/itemdb/1.png", image=image,
    )
    db_session = MagicMock()
    db_session.query.return_value.filter.return_value.first.return_value = stored
    db_session.query.return_value.filter.return_value.all.return_value = []
    session_cm = MagicMock()
    session_cm.__enter__.return_value = db_session
    ops.Session = MagicMock(return_value=session_cm)
    ops.Embed = _TemplateEmbed
    return ops.DatabaseOperations()


@pytest.mark.asyncio
async def test_saved_large_image_reaches_the_embed_and_the_upload():
    embed = await _ops_with_template("{image_url}").get_group_embed("drop", 463)
    assert embed.image is not None and embed.image.url == "{image_url}"
    embed = replace_placeholders(embed, {"{image_url}": SHOT})
    assert embed.image.url == SHOT
    assert embed_image_to_attachment(embed, ["abc123.jpg"])
    assert embed.image.url == "attachment://abc123.jpg"


@pytest.mark.asyncio
async def test_template_without_large_image_has_none():
    embed = await _ops_with_template(None).get_group_embed("drop", 463)
    assert embed.image is None


# ── {total_value} ─────────────────────────────────────────────────────────────
# The embed editor documents and previews {total_value} as "1,624,461"; the
# bot sent the bare number ("20091"). Short form stays {item_value}.

def test_total_value_has_thousands_separators():
    from utils.format import format_exact_value

    assert format_exact_value(20091) == "20,091"
    assert format_exact_value(1624461) == "1,624,461"
    assert format_exact_value(999) == "999"
    assert format_exact_value(0) == "0"
    assert format_exact_value(None) == "0"


def test_total_value_inside_a_code_block_template():
    # Rinev's field: ```{total_value}``` with the value's own backticks.
    from utils.format import format_exact_value, replace_placeholders_in_text

    out = replace_placeholders_in_text(
        "```{total_value}```", {"{total_value}": f"`{format_exact_value(20091)}`"})
    assert out == "```20,091```"
