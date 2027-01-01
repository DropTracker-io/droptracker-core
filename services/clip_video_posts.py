"""Adds finished clip videos to the Discord messages they belong to.

The core bot calls :func:`run_once` every few seconds. All bookkeeping and the
rules are in ``db.clip_videos``; this file only talks to Discord.

The video is added to the message itself. Where it and the screenshot go is
the clan's choice: next to each other above the post, or inside it, for which
``utils.clip_card`` rebuilds the post. A choice that does not work for a post
(no screenshot, too long, refused by Discord) falls back to the video above
it. Where the message cannot be changed at all (it was a Components V2 message
already, or Discord refuses the edit) the video is sent as a reply that pings
nobody.

Every way of adding it also adds a button that opens the clip in the website's
3D viewer (``post["viewer"]``); a message that takes no buttons goes without.

A screenshot shown inside the embed is an uploaded file that Discord leaves
out of the message's ``attachments``, so an edit cannot name it to keep it. It
is fetched and uploaded again in the same edit instead.
"""
from __future__ import annotations

import asyncio
import os
import re
import tempfile
import urllib.request

from db import clip_videos
from utils import clip_card

FILE_NAME = clip_card.VIDEO
_COMPONENTS_V2 = clip_card.V2
_UPLOADED = re.compile(
    r"https://(?:cdn\.discordapp\.com|media\.discordapp\.net)/attachments/\d+/\d+/([\w.-]+)")
#: What an embed may be sent with; Discord adds more to the ones it returns.
_EMBED_KEYS = ("title", "description", "url", "timestamp", "color", "footer", "image",
               "thumbnail", "author", "fields")
_MAX_IMAGE = 10 * 1024 * 1024


def _in_session(work, *args, **kwargs):
    from db.models import Session

    s = Session()
    try:
        return work(s, *args, **kwargs)
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


def _fetch(url: str) -> bytes:
    request = urllib.request.Request(
        url, headers={"User-Agent": "DiscordBot (https://www.droptracker.io, 1.0)"})
    with urllib.request.urlopen(request, timeout=20) as r:
        data = r.read(_MAX_IMAGE + 1)
    if not data or len(data) > _MAX_IMAGE:
        raise ValueError("the screenshot is empty or too large")
    return data


async def _own_pictures(message) -> tuple[list, dict]:
    """The message's embeds ready to be sent again, and the files they show."""
    embeds, files = [], {}
    for embed in message.get("embeds") or []:
        embed = {k: embed[k] for k in _EMBED_KEYS if embed.get(k) not in (None, [], "")}
        for part in ("image", "thumbnail"):
            url = (embed.get(part) or {}).get("url") or ""
            if part in embed:
                embed[part] = {"url": url}
            uploaded = _UPLOADED.match(url)
            if uploaded:
                name = f"{len(files)}_{uploaded[1]}"
                files[name] = await asyncio.to_thread(_fetch, url)
                embed[part] = {"url": f"attachment://{name}"}
        for part in ("footer", "author"):
            if part in embed:
                embed[part] = {k: v for k, v in embed[part].items() if not k.startswith("proxy_")}
        embeds.append(embed)
    return embeds, files


async def _take_screenshot(message, embeds: list, files: dict) -> str | None:
    """Take the screenshot out of the message, to be placed somewhere else.

    It is the file above the post, or else the large image of an embed. Changes
    ``embeds`` and ``files``. Returns its URL, None if there is no screenshot
    or more than that is attached.
    """
    attached = message.get("attachments") or []
    if attached:
        ending = os.path.splitext(attached[0].get("filename") or "")[1].lower()
        if len(attached) > 1 or ending not in clip_card.IMAGE_ENDINGS:
            return None
        data = await asyncio.to_thread(_fetch, attached[0]["url"])
    else:
        embed = next((e for e in embeds if (e.get("image") or {}).get("url")), None)
        if embed is None:
            return None
        url = embed.pop("image")["url"]
        old = url.removeprefix("attachment://")
        if old not in files:
            return url  # A picture on some website: it can only be linked to.
        data, ending = files.pop(old), os.path.splitext(old)[1].lower()
    files[clip_card.SHOT + ending] = data
    return f"attachment://{clip_card.SHOT}{ending}"


async def _arranged(message, layout: str, locale: str, viewer: str | None = None) -> tuple[dict, dict] | None:
    """``(payload, files)`` of the edit for the clan's layout.

    None when that is no different from the video above the post, or it cannot
    be done for this one.
    """
    if layout not in clip_card.LAYOUTS or layout == clip_card.DEFAULT_LAYOUT:
        return None
    if not message.get("embeds") and layout != "switch_button":
        return None  # Plain text: both are above or below it as it is.
    if message.get("attachments") and layout == "both_above":
        return None
    embeds, files = await _own_pictures(message)
    shot = await _take_screenshot(message, embeds, files)
    if shot is None:
        return None
    if layout == "both_above":
        return ({"embeds": embeds}, files) if shot.startswith("attachment://") else None
    if layout == "switch_button" and not shot.startswith("attachment://"):
        return None
    try:
        return clip_card.build(message, embeds, shot, layout, locale, viewer), files
    except clip_card.DoesNotFit:
        return None


async def _upload(call, payload: dict, path: str, pictures: dict | None = None, keep=(), listed=True):
    """``call(payload, files=[...])`` with the video under a plain name.

    The files go as paths: given an ``interactions.File`` the library writes
    its own ``attachments`` over ours, which would drop what we ``keep``.
    A card must not list its files (``utils.clip_card``): ``listed=False``.
    """
    with tempfile.TemporaryDirectory() as folder:
        files = []
        for name, data in (pictures or {}).items():
            files.append(os.path.join(folder, name))
            with open(files[-1], "wb") as f:
                f.write(data)
        files.append(os.path.join(folder, FILE_NAME))
        os.symlink(path, files[-1])
        if listed:
            payload["attachments"] = [*keep, *({"id": i, "filename": os.path.basename(f)}
                                               for i, f in enumerate(files))]
        return await call(payload, files=files)


async def _status_of(work):
    """``(result, HTTP status or None)`` of a Discord call."""
    try:
        return await work, None
    except Exception as exc:
        status = getattr(exc, "status", None)
        if status is None:
            raise
        return None, int(status)


def _outdated(message, path: str) -> bool:
    """Whether the video above a post is another file than this one. Not told
    for a video inside a post: Discord gives no size for it."""
    there = [a.get("size") for a in message.get("attachments") or [] if a.get("filename") == FILE_NAME]
    return (not int(message.get("flags") or 0) & _COMPONENTS_V2
            and any(size and size != os.path.getsize(path) for size in there))


def _buttons(message, post: dict, locale: str) -> dict:
    """The part of an edit that adds the viewer's button to a post that is not a card."""
    rows = clip_card.with_viewer(message, post.get("viewer"), locale)
    return {} if rows is None else {"components": rows}


def _size(url: str) -> int:
    request = urllib.request.Request(
        url, method="HEAD", headers={"User-Agent": "DiscordBot (https://www.droptracker.io, 1.0)"})
    with urllib.request.urlopen(request, timeout=20) as r:
        return int(r.headers.get("Content-Length") or 0)


async def _replaced(http, post: dict, message: dict) -> bool:
    """Put a video that was made again inside a card, where the old one is.

    The new file is uploaded under the same name. Whether Discord then shows
    the new one is checked by its size, since a card does not list its files.
    False if the card still has the old video.
    """
    channel, message_id = post["channel_id"], post["message_id"]
    payload = clip_card.showing_video(message)
    if payload is None:
        return False
    edited, status = await _status_of(_upload(
        lambda payload, files: http.edit_message(payload, channel, message_id, files=files),
        payload, post["path"], listed=False))
    if not edited:
        if status is None or status >= 500 or status == 429:
            raise RuntimeError(f"Discord did not take the video (HTTP {status})")
        print(f"clip videos: card {message_id} refused a new video: HTTP {status}")
        return False
    after, status = await _status_of(http.get_message(channel, message_id))
    url = clip_card.video_url(after or {})
    try:
        return bool(url) and await asyncio.to_thread(_size, url) == os.path.getsize(post["path"])
    except (OSError, ValueError) as exc:
        print(f"clip videos: new video of card {message_id} not checked: {exc}")
        return False


async def add_video(http, post: dict) -> None:
    """Put the video on one message. Raises ``LookupError`` if it is gone."""
    channel, message_id = post["channel_id"], post["message_id"]
    message, status = await _status_of(http.get_message(channel, message_id))
    if status in (403, 404):
        raise LookupError(f"the message cannot be read (HTTP {status})")
    if not message:
        raise RuntimeError(f"the message could not be read (HTTP {status})")
    if post.get("replace") and clip_card.is_card(message):
        if await _replaced(http, post, message):
            return
        raise LookupError("the post kept its old video")  # No second post for a remake.
    elif post.get("replace") or _outdated(message, post["path"]):  # Made again: this one takes its place.
        message = {**message, "attachments": [a for a in message.get("attachments") or []
                                              if a.get("filename") != FILE_NAME]}
    elif clip_card.has_video(message):
        return  # An earlier try got through after all.

    if not int(message.get("flags") or 0) & _COMPONENTS_V2:
        try:
            locale = post.get("locale") or "en"
            arranged = await _arranged(message, post.get("layout"), locale, post.get("viewer"))
            embeds, pictures = await _own_pictures(message)
        except (OSError, ValueError) as exc:  # Never risk the screenshot: reply.
            print(f"clip videos: screenshot of message {message_id} not read: {exc}")
        else:
            attached = [{"id": a["id"]} for a in message.get("attachments") or []]
            buttons = _buttons(message, post, locale)
            plain = {"embeds": embeds} if pictures else {}
            edits = []
            if arranged:  # A card has the button in it already.
                payload, files = arranged
                edits.append((payload if "components" in payload else {**payload, **buttons}, files, ()))
            edits.append(({**plain, **buttons}, pictures, attached))
            if buttons:  # A message that takes no buttons still gets its video.
                edits.append((plain, pictures, attached))
            for payload, files, keep in edits:
                edited, status = await _status_of(_upload(
                    lambda payload, files: http.edit_message(payload, channel, message_id, files=files),
                    payload, post["path"], files, keep))
                if edited:
                    return
                if status is None or status >= 500 or status == 429:
                    raise RuntimeError(f"Discord did not take the video (HTTP {status})")
                print(f"clip videos: message {message_id} refused an edit "
                      f"({post.get('layout')}): HTTP {status}")

    if post.get("replace"):
        raise LookupError("the message did not take the new video")
    sent, status = await _status_of(_upload(
        lambda payload, files: http.create_message(payload, channel, files=files),
        {"message_reference": {"message_id": message_id, "fail_if_not_exists": True},
         "allowed_mentions": {"parse": [], "replied_user": False},
         "nonce": f"clip-{post['id']}", "enforce_nonce": True,
         **({"components": [clip_card.viewer_row(post["viewer"], post.get("locale") or "en")]}
            if post.get("viewer") else {})}, post["path"]))
    if not sent:
        raise RuntimeError(f"Discord refused the video (HTTP {status})")


async def run_once(bot) -> int:
    """One pass. Returns how many messages got their video."""
    added = 0
    for post in await asyncio.to_thread(_in_session, clip_videos.tick):
        error, final = None, False
        try:
            await asyncio.wait_for(add_video(bot.http, post), timeout=90)
            added += 1
        except LookupError as exc:
            error, final = str(exc), True
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
        await asyncio.to_thread(_in_session, clip_videos.settle_post, post["id"], error, final=final)
    return added


async def remember(channel, message, *, group_id, player_id, notification_type, guids) -> None:
    """Note a notification that was just posted. Never raises."""
    if notification_type not in clip_videos.POST_TYPES or not guids or not group_id:
        return
    try:
        guild = getattr(channel, "guild", None)
        await asyncio.to_thread(
            _in_session, clip_videos.record_post, group_id=group_id, player_id=player_id,
            notification_type=notification_type, guids=guids,
            guild_id=getattr(guild, "id", None),
            channel_id=getattr(channel, "id", None), message_id=message.id)
    except Exception as exc:
        print(f"clip videos: could not note a message: {type(exc).__name__}: {exc}")
