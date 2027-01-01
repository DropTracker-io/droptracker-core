"""Notification posts rebuilt so a video can sit inside them.

A bot cannot put a video in a Discord embed, and an uploaded file is always
drawn above it. Only a Components V2 message can show a video in its body, so
for two of a clan's choices (``LAYOUTS``) ``services.clip_video_posts`` turns
the finished post into one that looks like its embed:

* ``video_inside``: the screenshot above, the video in the post;
* ``switch_button``: one of the two in the post, and a button that swaps them.

Every post with a video also gets a button that opens the clip in the
website's 3D viewer (:func:`viewer_row`), next to the swap button if it has one.

This cannot be undone on Discord's side, so whatever edits a post afterwards
has to come through here too (:func:`with_embed`, :func:`with_note`). Nothing
in this file talks to Discord or the database.
"""
from __future__ import annotations

import copy
import os
import re
from datetime import datetime
from urllib.parse import unquote, urlparse

from utils.i18n import LOCALES, tr

LAYOUTS = ("video_above", "video_inside", "both_above", "switch_button")
DEFAULT_LAYOUT = LAYOUTS[0]

VIDEO = "clip.mp4"
#: The screenshot's name on a card, plus its own ending.
SHOT = "screenshot"
IMAGE_ENDINGS = (".png", ".jpg", ".jpeg", ".gif", ".webp")
_LIKELY = (".jpg", ".png", ".jpeg", ".webp", ".gif")
BUTTON = "clip_view"
#: The field staff changes are written down in, in any language.
HISTORY = frozenset(tr("History", locale) for locale in LOCALES)

V2 = 1 << 15
LINK, MAX_ROWS = 5, 5
ROW, BUTTON_TYPE, SECTION, TEXT, THUMBNAIL, GALLERY, CONTAINER = 1, 2, 9, 10, 11, 12, 17
MAX_COMPONENTS = 40
MAX_TEXT = 4000

_CDN_FILE = re.compile(
    r"https://(?:cdn\.discordapp\.com|media\.discordapp\.net)/attachments/\d+/\d+/([^/?#]+)")
_MARKDOWN = re.compile(r"([\\*_~`|<\[\]])")


class DoesNotFit(ValueError):
    """The post is too long to be a card."""


# --------------------------------------------------------------------------- #
# From an embed
# --------------------------------------------------------------------------- #
def _text(content: str) -> dict:
    return {"type": TEXT, "content": content}


def _gallery(url: str) -> dict:
    return {"type": GALLERY, "items": [{"media": {"url": url}}]}


def _plain(text) -> str:
    """Text Discord does not format in an embed's author and footer lines."""
    return _MARKDOWN.sub(r"\\\1", str(text))


def _heading(embed: dict) -> str:
    lines = []
    author = (embed.get("author") or {})
    if author.get("name"):
        name = _plain(author["name"])
        lines.append(f"-# [{name}]({author['url']})" if author.get("url") else f"-# {name}")
    if embed.get("title"):
        title = " ".join(str(embed["title"]).split())
        if embed.get("url"):
            title = f"[{re.sub(r'([][])', lambda m: chr(92) + m[1], title)}]({embed['url']})"
        lines.append(f"### {title}")
    if embed.get("description"):
        lines.append(str(embed["description"]))
    return "\n".join(lines)


def _field(field: dict) -> str:
    name = str(field.get("name") or "").strip("​ \n")
    value = str(field.get("value") or "").strip("​ \n")
    if not name or not value:
        return name and f"**{name}**" or value
    if field.get("inline") and "\n" not in value and not value.startswith(("```", ">", "#", "-")):
        return f"**{name.rstrip(':')}:** {value}"
    return f"**{name}**\n{value}"


def _is_note(field: dict) -> bool:
    return field.get("name") in HISTORY


def _footer(embed: dict) -> str:
    said = [_plain(line) for line in str((embed.get("footer") or {}).get("text") or "").split("\n") if line.strip()]
    if embed.get("timestamp"):
        try:
            at = datetime.fromisoformat(str(embed["timestamp"]).replace("Z", "+00:00"))
            stamp = f"<t:{int(at.timestamp())}:f>"
            said = [*said[:-1], f"{said[-1]} • {stamp}"] if said else [stamp]
        except ValueError:
            pass
    return "\n".join(f"-# {line}" for line in said)


def _container(embed: dict, media: list) -> dict:
    """One embed as a container. ``media`` goes where an embed has its image."""
    heading = _heading(embed)
    fields = [f for f in embed.get("fields") or [] if not _is_note(f)]
    facts = "\n".join(filter(None, map(_field, fields)))
    parts = []
    thumbnail = (embed.get("thumbnail") or {}).get("url")
    if not heading:
        heading, facts = facts, ""
    if thumbnail and heading:
        parts.append({"type": SECTION, "components": [_text(heading)],
                      "accessory": {"type": THUMBNAIL, "media": {"url": thumbnail}}})
    elif heading:
        parts.append(_text(heading))
    if facts:
        parts.append(_text(facts))
    if (embed.get("image") or {}).get("url"):
        parts.append(_gallery(embed["image"]["url"]))
    parts += media
    parts += [_text(f"**{f['name']}**\n{f['value']}") for f in embed.get("fields") or [] if _is_note(f)]
    footer = _footer(embed)
    if footer:
        parts.append(_text(footer))
    out = {"type": CONTAINER, "components": parts}
    if embed.get("color") is not None:
        out["accent_color"] = int(embed["color"])
    return out


def _switch(showing_video: bool, locale: str, shot: str) -> dict:
    """The button. It carries the screenshot's name, which Discord does not
    tell while the video is the one shown."""
    label = tr("Show screenshot", locale) if showing_video else tr("Show video", locale)
    return {"type": ROW, "components": [
        {"type": BUTTON_TYPE, "style": 2, "label": label, "custom_id": f"{BUTTON}:{locale}:{shot}"}]}


def _viewer(url: str, locale: str) -> dict:
    return {"type": BUTTON_TYPE, "style": LINK, "label": tr("Open in 3D viewer", locale), "url": url}


def viewer_row(url: str, locale: str = "en") -> dict:
    """A row with the button that opens the clip in the website's viewer."""
    return {"type": ROW, "components": [_viewer(url, locale)]}


def with_viewer(message: dict, url: str | None, locale: str = "en") -> list | None:
    """The buttons of a post that is not a card, with the viewer's added.
    None if there is no link, no room, or it has one already."""
    rows = _clean(message.get("components") or [])
    if (not url or len(rows) >= MAX_ROWS or any(r.get("type") != ROW for r in rows)
            or any(c.get("url") == url for c in _walk(rows))):
        return None
    return [*rows, viewer_row(url, locale)]


def build(message: dict, embeds: list, shot: str, layout: str, locale: str = "en",
          viewer: str | None = None) -> dict:
    """The edit that turns ``message`` into a card.

    ``embeds`` without the screenshot; ``shot`` is its URL (``attachment://``
    for an upload); ``viewer`` the link for the viewer's button. Raises
    :class:`DoesNotFit`.
    """
    video = _gallery(f"attachment://{VIDEO}")
    above, media = [], [video]
    if layout == "switch_button":
        media.append(_switch(True, locale, _file_name(shot)))
        if viewer:
            media[-1]["components"].append(_viewer(viewer, locale))
    else:
        above = [_gallery(shot)]
        if viewer:
            media.append(viewer_row(viewer, locale))
    parts = [_text(message["content"])] if (message.get("content") or "").strip() else []
    parts += above
    if embeds:
        parts += [_container(e, media if i == 0 else []) for i, e in enumerate(embeds)]
    else:
        parts += media
    parts += _clean(message.get("components") or [])
    return _payload(parts)


def _payload(parts: list) -> dict:
    found = list(_walk(parts))
    if len(found) > MAX_COMPONENTS or sum(len(c.get("content") or "") for c in found) > MAX_TEXT:
        raise DoesNotFit("the post is too long to hold a video")
    return {"flags": V2, "content": None, "embeds": [], "components": parts,
            "allowed_mentions": {"parse": []}}


# --------------------------------------------------------------------------- #
# A card that is already on Discord
#
# Checked on Discord, 2026-12-30: a file that no component shows stays on the
# message and can be shown again by its name, but Discord never lists it. An
# edit must leave ``attachments`` out: with it, even naming every file by id,
# Discord finds none of them and refuses the edit.
# --------------------------------------------------------------------------- #
def _walk(parts):
    for part in parts or []:
        yield part
        yield from _walk(part.get("components"))
        if part.get("accessory"):
            yield part["accessory"]


def _media(parts):
    for part in _walk(parts):
        if part.get("media"):
            yield part["media"]
        for item in part.get("items") or []:
            if item.get("media"):
                yield item["media"]


def _file_name(url: str) -> str | None:
    """The name of an uploaded file from its link, or None for any other link."""
    if url.startswith("attachment://"):
        return url[len("attachment://"):]
    found = _CDN_FILE.match(url)
    return unquote(found[1]) if found else None


def _clean(parts: list) -> list:
    """Components as Discord returned them, ready to be sent again."""
    parts = copy.deepcopy(parts)
    for part in _walk(parts):
        part.pop("id", None)
        if part.get("media"):
            part["media"] = _sendable(part["media"])
        for item in part.get("items") or []:
            item["media"] = _sendable(item["media"])
    return parts


def _sendable(media: dict) -> dict:
    name = _file_name(media["url"])
    return {"url": f"attachment://{name}" if name else media["url"]}


def _button(message: dict) -> dict | None:
    """The switch button of a card, if it has one."""
    return next((c for c in _walk(message.get("components")) if button_locale(c.get("custom_id"))), None)


def has_video(message: dict) -> bool:
    """Whether the video is on ``message``, shown or behind the button."""
    return (any(a.get("filename") == VIDEO for a in message.get("attachments") or [])
            or any(_file_name(m.get("url") or "") == VIDEO for m in _media(message.get("components")))
            or _button(message) is not None)


def video_url(message: dict) -> str | None:
    """Discord's link to the video a card shows; None while it shows the screenshot."""
    return next((m["url"] for m in _media(message.get("components"))
                 if _file_name(m.get("url") or "") == VIDEO), None)


def showing_video(message: dict) -> dict | None:
    """The edit that leaves a card as it is, with its video the one shown.
    None if this is not a card or it cannot be told how."""
    if video_url(message):
        return _payload(_clean(message.get("components") or []))
    return next(iter(swapped(message)), None)


def is_card(message: dict) -> bool:
    """Whether ``message`` is a post this file made."""
    return bool(int(message.get("flags") or 0) & V2) and has_video(message)


def _shows(part: dict) -> str | None:
    """The clip file (video or screenshot) a gallery shows."""
    if part.get("type") != GALLERY or len(part.get("items") or []) != 1:
        return None
    name = _file_name(part["items"][0]["media"]["url"]) or ""
    return name if name == VIDEO or os.path.splitext(name)[0] == SHOT else None


def button_locale(custom_id) -> str | None:
    """The language in a switch button's id; None for any other button."""
    name, locale, _ = (str(custom_id or "") + "::").split(":", 2)
    return (locale or "en") if name == BUTTON else None


def swapped(message: dict) -> list:
    """The edits that show the other of the two, to be tried in this order.

    More than one only for a button that does not say what the screenshot is
    called (those made on 2026-12-29). Empty if this is not such a post.
    """
    parts = _clean(message.get("components") or [])
    # The gallery right before the button; walked flat, it comes before its row.
    gallery = shown = None
    for part in _walk(parts):
        if _shows(part):
            gallery, shown = part, _shows(part)
        elif part.get("type") == ROW and any(
                button_locale(b.get("custom_id")) for b in part.get("components") or []):
            break
    else:
        return []
    if gallery is None:
        return []
    custom_id = _button({"components": [part]})["custom_id"]
    locale, named = button_locale(custom_id), custom_id.split(":")[2:]
    shots = [shown] if shown != VIDEO else named or [SHOT + e for e in _LIKELY]
    edits = []
    for shot in shots:
        to_video = shown != VIDEO
        gallery["items"] = [{"media": {"url": f"attachment://{VIDEO if to_video else shot}"}}]
        # Only the swap button is new: the viewer's stays beside it.
        part["components"] = [_switch(to_video, locale, shot)["components"][0] if button_locale(b.get("custom_id"))
                              else b for b in part["components"]]
        edits.append(copy.deepcopy(_payload(parts)))
    return edits


def with_embed(message: dict, embed: dict) -> dict:
    """The edit that gives a card new text. Its video, screenshot and button stay."""
    parts = _clean(message.get("components") or [])
    at = next((i for i, p in enumerate(parts) if p["type"] == CONTAINER), None)
    if at is None:
        raise DoesNotFit("a post without an embed")
    old, media = parts[at]["components"], []
    for i, part in enumerate(old):
        if _shows(part):
            media = old[i:i + 2] if i + 1 < len(old) and old[i + 1]["type"] == ROW else [part]
            break
    embed = {k: v for k, v in embed.items() if k != "image"}
    parts[at] = _container(embed, media)
    return _payload(parts)


def _notes(parts) -> dict | None:
    for part in _walk(parts):
        if part.get("type") == TEXT and part["content"].partition("\n")[0].strip("*") in HISTORY:
            return part
    return None


def note(message: dict) -> str | None:
    """The lines of a card's History, as the embed's field held them."""
    part = _notes(message.get("components"))
    return part["content"].partition("\n")[2] if part else None


def with_note(message: dict, line: str, locale: str = "en") -> dict:
    """The edit that adds a small line to a card's History."""
    parts = _clean(message.get("components") or [])
    part = _notes(parts)
    if part:
        part["content"] += f"\n-# {line}"
    else:
        home = next((p["components"] for p in parts if p["type"] == CONTAINER), parts)
        home.append(_text(f"**{tr('History', locale)}**\n-# {line}"))
    return _payload(parts)
