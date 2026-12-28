"""A player's own recorder clips. Private: only the account's owner sees them.

  GET    /api/v1/me/clips                     -> how many clips each account has
  GET    /api/v1/me/players/{playerId}/clips  -> the clips of one linked account
  GET    /api/v1/me/clips/{clipId}            -> one clip and whether it can be played
  POST   /api/v1/me/clips/{clipId}/open       -> prepare it for the viewer
  GET    /api/v1/me/clips/{clipId}/bundle     -> the playable file
  DELETE /api/v1/me/clips/{clipId}            -> remove it for good

Someone else's clip and one that does not exist answer the same 404.
"""
from __future__ import annotations

import asyncio
import json
import os

from quart import Blueprint, jsonify, send_file

from db import Player
from db import player_clips as clips
from web_api.common import abort_problem, db_session, private_no_store
from web_api.deps import current_user_id

player_clips_bp = Blueprint("v1_player_clips", __name__)


def _clip_dict(clip) -> dict:
    try:
        moments = json.loads(clip.moments or "[]")
    except ValueError:
        moments = []
    return {
        "id": clip.id,
        "player_id": clip.player_id,
        "created_at": clip.created_at.isoformat() + "Z",
        "custom": bool(clip.custom),
        "moments": [{"type": m[0], "name": m[1]} for m in moments],
        "seconds": clip.seconds,
    }


async def _with_clip(clip_id: str, work):
    """Run ``work(session, clip)`` on the caller's own clip, or abort 404."""
    user_id = current_user_id()

    def _run():
        with db_session() as s:
            clip = clips.owned_clip(s, user_id, clip_id)
            if clip is None:
                abort_problem(404, "Not found", "No such clip.")
            try:
                return work(s, clip)
            except clips.ClipError as refused:
                abort_problem(refused.status, "Not available", refused.message,
                              extra={"code": refused.code})

    return await asyncio.to_thread(_run)


@player_clips_bp.get("/me/clips")
async def count_my_clips():
    """Accounts without clips are left out: the site offers no button for them."""
    user_id = current_user_id()

    def _load():
        from sqlalchemy import func

        from db.models import PlayerClip

        with db_session() as s:
            rows = (s.query(PlayerClip.player_id, func.count(PlayerClip.id))
                    .join(Player, Player.player_id == PlayerClip.player_id)
                    .filter(PlayerClip.user_id == user_id, Player.user_id == user_id)
                    .group_by(PlayerClip.player_id).all())
            return {"players": [{"player_id": p, "clips": n} for p, n in rows]}

    return private_no_store(jsonify(await asyncio.to_thread(_load)))


@player_clips_bp.get("/me/players/<int:player_id>/clips")
async def list_my_player_clips(player_id: int):
    user_id = current_user_id()

    def _load():
        from db.models import PlayerClip

        with db_session() as s:
            player = (s.query(Player).filter(Player.player_id == player_id,
                                             Player.user_id == user_id).first())
            if player is None:
                abort_problem(404, "Not found", "That is not one of your accounts.")
            rows = (s.query(PlayerClip)
                    .filter(PlayerClip.player_id == player_id, PlayerClip.user_id == user_id)
                    .order_by(PlayerClip.created_at.desc(), PlayerClip.id.desc()).all())
            return {
                "player_id": player.player_id,
                "player_name": player.player_name,
                "custom_max": clips.MAX_CUSTOM,
                "automatic_max": clips.MAX_AUTOMATIC,
                "clips": [_clip_dict(c) for c in rows],
            }

    return private_no_store(jsonify(await asyncio.to_thread(_load)))


def _detail(clip, state: dict) -> dict:
    return {**_clip_dict(clip), "state": state["state"], "start": state["start"],
            "error": state["error"]}


@player_clips_bp.get("/me/clips/<clip_id>")
async def get_my_clip(clip_id: str):
    payload = await _with_clip(
        clip_id, lambda s, clip: _detail(clip, clips.clip_state(clip.player_id, clip.id)))
    return private_no_store(jsonify(payload))


@player_clips_bp.post("/me/clips/<clip_id>/open")
async def open_my_clip(clip_id: str):
    payload = await _with_clip(
        clip_id, lambda s, clip: _detail(clip, clips.request_conversion(s, clip)))
    return private_no_store(jsonify(payload))


@player_clips_bp.get("/me/clips/<clip_id>/bundle")
async def get_my_clip_bundle(clip_id: str):
    def _find(s, clip):
        if clips.clip_state(clip.player_id, clip.id)["state"] != "ready":
            abort_problem(409, "Not ready", "This clip has not been prepared yet.",
                          extra={"code": "not_ready"})
        path = clips.clip_path(clip.player_id, clip.id, ".bundle.gz")
        os.utime(path)  # Watched, so the converter keeps it a while longer.
        return path

    response = await send_file(await _with_clip(clip_id, _find), mimetype="application/gzip")
    response.headers["X-Content-Type-Options"] = "nosniff"
    return private_no_store(response)


@player_clips_bp.delete("/me/clips/<clip_id>")
async def delete_my_clip(clip_id: str):
    def _delete(s, clip):
        player_id = clip.player_id
        s.delete(clip)
        s.commit()
        clips.delete_files(player_id, clip_id)

    await _with_clip(clip_id, _delete)
    return private_no_store(jsonify({"ok": True}))
