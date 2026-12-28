"""Adds finished clip videos to the Discord messages they belong to.

The core bot calls :func:`run_once` every few seconds. All bookkeeping and the
rules are in ``db.clip_videos``; this file only talks to Discord.

The video is added to the message itself, next to its screenshot. Where that
is not possible (Discord does not allow it on Components V2 messages, or it
refuses the edit) the video is sent as a reply that pings nobody.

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

FILE_NAME = "clip.mp4"
_COMPONENTS_V2 = 1 << 15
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


def _has_video(message) -> bool:
    return any(a.get("filename") == FILE_NAME for a in message.get("attachments") or [])


def _fetch(url: str) -> bytes:
    request = urllib.request.Request(
        url, headers={"User-Agent": "DiscordBot (https://www.droptracker.io, 1.0)"})
    with urllib.request.urlopen(request, timeout=20) as r:
        data = r.read(_MAX_IMAGE + 1)
    if not data or len(data) > _MAX_IMAGE:
        raise ValueError("the screenshot is empty or too large")
    return data


async def _own_pictures(message) -> tuple[list | None, dict]:
    """The message's embeds ready to be sent again, and the files they show.

    ``(None, {})`` when no embed shows an uploaded file: leave them alone then.
    """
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
    return (embeds, files) if files else (None, {})


async def _upload(call, payload: dict, path: str, pictures: dict | None = None, keep=()):
    """``call(payload, files=[...])`` with the video under a plain name.

    The files go as paths: given an ``interactions.File`` the library writes
    its own ``attachments`` over ours, which would drop what we ``keep``.
    """
    with tempfile.TemporaryDirectory() as folder:
        files = []
        for name, data in (pictures or {}).items():
            files.append(os.path.join(folder, name))
            with open(files[-1], "wb") as f:
                f.write(data)
        files.append(os.path.join(folder, FILE_NAME))
        os.symlink(path, files[-1])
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


async def add_video(http, post: dict) -> None:
    """Put the video on one message. Raises ``LookupError`` if it is gone."""
    channel, message_id = post["channel_id"], post["message_id"]
    message, status = await _status_of(http.get_message(channel, message_id))
    if status in (403, 404):
        raise LookupError(f"the message cannot be read (HTTP {status})")
    if not message:
        raise RuntimeError(f"the message could not be read (HTTP {status})")
    if _has_video(message):
        return  # An earlier try got through after all.

    if not int(message.get("flags") or 0) & _COMPONENTS_V2:
        try:
            embeds, pictures = await _own_pictures(message)
        except (OSError, ValueError) as exc:  # Never risk the screenshot: reply.
            print(f"clip videos: screenshot of message {message_id} not read: {exc}")
        else:
            edited, status = await _status_of(_upload(
                lambda payload, files: http.edit_message(payload, channel, message_id, files=files),
                {"embeds": embeds} if embeds else {}, post["path"], pictures,
                [{"id": a["id"]} for a in message.get("attachments") or []]))
            if edited:
                return
            if status is None or status >= 500 or status == 429:
                raise RuntimeError(f"Discord did not take the video (HTTP {status})")

    sent, status = await _status_of(_upload(
        lambda payload, files: http.create_message(payload, channel, files=files),
        {"message_reference": {"message_id": message_id, "fail_if_not_exists": True},
         "allowed_mentions": {"parse": [], "replied_user": False},
         "nonce": f"clip-{post['id']}", "enforce_nonce": True}, post["path"]))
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
