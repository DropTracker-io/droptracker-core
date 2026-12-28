"""A player's own recorder clips. Private: only the account's owner sees them.

  GET    /api/v1/me/clips                     -> how many clips each account has
  GET    /api/v1/me/players/{playerId}/clips  -> the clips of one linked account
  GET    /api/v1/me/clips/{clipId}            -> one clip and whether it can be played
  POST   /api/v1/me/clips/{clipId}/open       -> prepare it for the viewer
  GET    /api/v1/me/clips/{clipId}/bundle     -> the playable file
  DELETE /api/v1/me/clips/{clipId}            -> remove it for good
  GET    /api/v1/me/clips/{clipId}/video      -> whether there is an MP4
  POST   /api/v1/me/clips/{clipId}/video      -> have one made
  GET    /api/v1/me/clips/{clipId}/video/file -> the MP4

  GET    /api/v1/admin/clips                  -> every clip (site staff)
  GET    /api/v1/admin/clips/overview         -> totals, videos, rented machines

Someone else's clip and one that does not exist answer the same 404. Site
staff may watch any clip (never the version with names and chat); each time
is written to the audit log.
"""
from __future__ import annotations

import asyncio
import json
import os

from quart import Blueprint, jsonify, request, send_file

from db import AuditLog, Player
from db import clip_videos as videos
from db import player_clips as clips
from web_api.common import abort_problem, db_session, parse_page, private_no_store
from web_api.deps import assert_superadmin, current_user_id, is_superadmin, load_user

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


def _staff_clip(s, user_id: int, clip_id: str):
    from db.models import PlayerClip

    if not clips.CLIP_ID.fullmatch(clip_id) or not is_superadmin(load_user(s, user_id)):
        return None
    return s.get(PlayerClip, clip_id)


async def _with_clip(clip_id: str, work, *, staff: str | None = None):
    """Run ``work(session, clip)`` on the caller's own clip, or abort 404.

    ``staff``: site staff may do this to anyone's clip; ``"log"`` also notes it.
    """
    user_id = current_user_id()

    def _run():
        with db_session() as s:
            clip = clips.owned_clip(s, user_id, clip_id)
            if clip is None and staff:
                clip = _staff_clip(s, user_id, clip_id)
                if clip is not None and staff == "log":
                    s.add(AuditLog(actor_user_id=user_id, group_id=None, action="clip.watch",
                                   target=f"clip:{clip_id} player:{clip.player_id}"))
                    s.commit()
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
        clip_id, lambda s, clip: _detail(clip, clips.clip_state(clip.player_id, clip.id)),
        staff="read")
    return private_no_store(jsonify(payload))


@player_clips_bp.post("/me/clips/<clip_id>/open")
async def open_my_clip(clip_id: str):
    payload = await _with_clip(
        clip_id, lambda s, clip: _detail(clip, clips.request_conversion(s, clip)),
        staff="read")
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

    response = await send_file(await _with_clip(clip_id, _find, staff="log"),
                               mimetype="application/gzip")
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


# --------------------------------------------------------------------------- #
# The MP4, for a browser that cannot make one itself
# --------------------------------------------------------------------------- #
@player_clips_bp.get("/me/clips/<clip_id>/video")
async def get_my_clip_video(clip_id: str):
    payload = await _with_clip(
        clip_id, lambda s, clip: videos.render_state(videos.find_render(s, clip.id, False)))
    return private_no_store(jsonify(payload))


@player_clips_bp.post("/me/clips/<clip_id>/video")
async def make_my_clip_video(clip_id: str):
    def _ask(s, clip):
        render = videos.request_render(s, clip, names=False, reason="request")
        s.commit()
        return videos.render_state(render)

    return private_no_store(jsonify(await _with_clip(clip_id, _ask)))


@player_clips_bp.get("/me/clips/<clip_id>/video/file")
async def get_my_clip_video_file(clip_id: str):
    def _find(s, clip):
        render = videos.find_render(s, clip.id, False)
        if videos.render_state(render)["state"] != "ready":
            abort_problem(409, "Not ready", "There is no video of this clip yet.",
                          extra={"code": "not_ready"})
        path = videos.video_path(render)
        os.utime(path)
        return path

    response = await send_file(await _with_clip(clip_id, _find), mimetype="video/mp4")
    response.headers["X-Content-Type-Options"] = "nosniff"
    return private_no_store(response)


# --------------------------------------------------------------------------- #
# Site staff
# --------------------------------------------------------------------------- #
@player_clips_bp.get("/admin/clips")
async def admin_list_clips():
    user_id = current_user_id()
    page, limit = parse_page(request, 50)
    search = " ".join((request.args.get("player") or "").split())[:40]

    def _load():
        from db.models import ClipRender, PlayerClip

        with db_session() as s:
            assert_superadmin(load_user(s, user_id))
            q = s.query(PlayerClip, Player.player_name).join(
                Player, Player.player_id == PlayerClip.player_id)
            if search:
                q = q.filter(Player.player_name.ilike(
                    search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%",
                    escape="\\"))
            total = q.count()
            rows = (q.order_by(PlayerClip.created_at.desc(), PlayerClip.id.desc())
                    .offset((page - 1) * limit).limit(limit).all())
            made: dict = {}
            if rows:
                for r in s.query(ClipRender).filter(ClipRender.clip_id.in_([c.id for c, _ in rows])):
                    made.setdefault(r.clip_id, []).append(
                        {"reason": r.reason, "status": r.status, "error": r.error})
            return {"page": page, "limit": limit, "total": total, "clips": [
                {**_clip_dict(c), "player_name": name, "bytes": c.bytes,
                 "state": clips.clip_state(c.player_id, c.id)["state"],
                 "videos": made.get(c.id, [])} for c, name in rows]}

    return private_no_store(jsonify(await asyncio.to_thread(_load)))


@player_clips_bp.get("/admin/clips/overview")
async def admin_clips_overview():
    user_id = current_user_id()

    def _load():
        with db_session() as s:
            assert_superadmin(load_user(s, user_id))
            return videos.overview(s)

    return private_no_store(jsonify(await asyncio.to_thread(_load)))
