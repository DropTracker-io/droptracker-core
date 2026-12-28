"""Adds finished clip videos to the Discord messages they belong to.

The core bot calls :func:`run_once` every few seconds. All bookkeeping and the
rules are in ``db.clip_videos``; this file only talks to Discord.

The video is added to the message itself, next to its screenshot. Where that
is not possible (Discord does not allow it on Components V2 messages, or it
refuses the edit) the video is sent as a reply that pings nobody.
"""
from __future__ import annotations

import asyncio
import os
import tempfile

from db import clip_videos

FILE_NAME = "clip.mp4"
_COMPONENTS_V2 = 1 << 15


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


async def _upload(call, payload: dict, path: str):
    """``call(payload, files=[...])`` with the video under a plain name.

    The file goes as a path: given an ``interactions.File`` the library writes
    its own ``attachments`` over ours, which would drop the screenshot.
    """
    with tempfile.TemporaryDirectory() as folder:
        named = os.path.join(folder, FILE_NAME)
        os.symlink(path, named)
        return await call(payload, files=[named])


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
        keep = [{"id": a["id"]} for a in message.get("attachments") or []]
        edited, status = await _status_of(_upload(
            lambda payload, files: http.edit_message(payload, channel, message_id, files=files),
            {"attachments": [*keep, {"id": 0, "filename": FILE_NAME}]}, post["path"]))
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
