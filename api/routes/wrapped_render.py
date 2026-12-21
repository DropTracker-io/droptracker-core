"""Wrapped media renderers: claim a job, upload, report back.

The video renderer runs on the owner's PC, which can only reach the public
intake API, so its endpoints live here rather than on the website API. See
``services/wrapped_media.py`` for the queue and ``scripts/
wrapped_render_worker.py`` for the client.

  POST /wrapped/render/claim               {kinds, worker} -> job, or 204
  POST /wrapped/render/jobs/<id>/complete  {worker, object_key, meta}
  POST /wrapped/render/jobs/<id>/fail      {worker, error}
  GET  /wrapped/render/status              queue depths

Auth is ``X-Wrapped-Render-Token`` == ``WRAPPED_RENDER_TOKEN``; with the env
unset every endpoint is a 404. The renderer never sees the site's own render
token: a claim hands it an expiring signed link to that one story's capture
page, and a presigned B2 PUT for the result, so the file goes straight to
storage and never through this API (nginx caps bodies at 16M here).
"""
from __future__ import annotations

import asyncio
import hmac
import os

from quart import Blueprint, jsonify, request

import logging

from api.core import get_db_session, redis_client

log = logging.getLogger(__name__)  # not api.core.logger: a LoggerClient has no .info

wrapped_render_bp = Blueprint("wrapped_render", __name__)

_UPLOAD_LINK_SECONDS = 2 * 3600


def _authorized() -> bool:
    expected = os.environ.get("WRAPPED_RENDER_TOKEN", "")
    given = request.headers.get("X-Wrapped-Render-Token", "")
    return bool(expected) and hmac.compare_digest(given, expected)


def _not_found():
    return jsonify({"error": "not found"}), 404


def _conn():
    return redis_client.client


def _site() -> str:
    from utils.site_urls import WEBSITE_URL

    return os.environ.get("WRAPPED_CAPTURE_SITE", "") or WEBSITE_URL


def _story_persona(subject, year: int) -> str | None:
    from services.wrapped_media import group_id_of

    s = get_db_session()
    try:
        gid = group_id_of(subject)
        if gid is not None:
            from services.wrapped_group import load_group_wrapped
            payload = load_group_wrapped(s, gid, year)
        else:
            from services.wrapped import load_wrapped
            payload = load_wrapped(s, int(subject), year)
        return ((payload or {}).get("facts") or {}).get("persona", {}).get("key")
    finally:
        s.close()


def _story_track(subject, year: int) -> tuple:
    """``(track name, download url)`` for a job. A clan plays the track its
    designer picked (or none); a player's story plays its persona's track.
    Both come from the hosted catalog: a job that carries ``track_url`` is
    never looked up in the worker's music folder, and a None url is silence."""
    from services import wrapped_design, wrapped_music
    from services import wrapped_media as wm
    from services.wrapped_media import group_id_of

    gid = group_id_of(subject)
    if gid is None:
        name = wm.pick_track(_story_persona(subject, year))
        slug = wrapped_music.slug_for_name(name) or wrapped_music.DEFAULT_TRACK
        name = next(n for sl, n, _m in wrapped_music.TRACKS if sl == slug)
        return name, wrapped_music.track_url(slug)

    s = get_db_session()
    try:
        slug = wrapped_design.music_slug(wrapped_design.load(s, gid, year))
    finally:
        s.close()
    if slug is None:
        return None, None
    name = next(n for sl, n, _m in wrapped_music.TRACKS if sl == slug)
    return name, wrapped_music.track_url(slug)


@wrapped_render_bp.post("/wrapped/render/claim")
async def claim_job():
    if not _authorized():
        return _not_found()
    from services import wrapped_media as wm
    from utils.b2_storage import generate_presigned_upload_url

    token = os.environ.get("BOARD_IMAGE_TOKEN", "")
    if not token:
        return jsonify({"error": "capture page is not configured on this server"}), 503
    body = await request.get_json(silent=True) or {}
    kinds = [k for k in (body.get("kinds") or ["video"]) if k in wm.KINDS]
    worker = str(body.get("worker") or "worker")[:80]
    if not kinds:
        return jsonify({"error": "no known kinds"}), 400

    job = await asyncio.to_thread(wm.claim, _conn(), kinds, worker)
    if job is None:
        return "", 204
    year, pid, kind = job["year"], job["player_id"], job["kind"]
    key = wm.object_key(year, pid, kind)
    content_type = wm.CONTENT_TYPES[kind]
    track, track_url = await asyncio.to_thread(_story_track, pid, year)
    job.update({
        "capture_url": wm.capture_url(_site(), token, pid, year),
        "object_key": key,
        "content_type": content_type,
        "upload_url": await asyncio.to_thread(
            generate_presigned_upload_url, key, content_type, _UPLOAD_LINK_SECONDS),
        "track": track,
        "track_url": track_url,
    })
    log.info(f"wrapped render: {worker} claimed {job['job_id']}")
    return jsonify(job)


def _parse(jid: str):
    from services import wrapped_media as wm

    try:
        return wm.parse_job_id(jid)
    except ValueError:
        return None


@wrapped_render_bp.post("/wrapped/render/jobs/<jid>/complete")
async def complete_job(jid: str):
    if not _authorized():
        return _not_found()
    from services import wrapped_media as wm
    from utils.b2_storage import get_public_video_url, object_exists

    parsed = _parse(jid)
    if parsed is None:
        return jsonify({"error": "bad job id"}), 400
    year, pid, kind = parsed
    body = await request.get_json(silent=True) or {}
    worker = str(body.get("worker") or "worker")[:80]
    key = str(body.get("object_key") or "")
    if not await asyncio.to_thread(wm.holds_lease, _conn(), jid, worker):
        return jsonify({"error": "this job is not yours (lease expired or reassigned)"}), 409
    if not wm.owns_object_key(key, year, pid, kind):
        return jsonify({"error": "object key does not belong to this job"}), 400
    if not await object_exists(key):
        return jsonify({"error": "upload not found in storage"}), 400

    url = get_public_video_url(key)
    meta = {k: body["meta"][k] for k in ("seconds", "bytes", "width", "height", "frames")
            if isinstance(body.get("meta"), dict) and k in body["meta"]}

    def _attach():
        s = get_db_session()
        try:
            ok = wm.attach_media(s, pid, year, kind, url, meta)
            s.commit()
            return ok
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    linked = await asyncio.to_thread(_attach)
    await asyncio.to_thread(wm.mark_done, _conn(), jid, url, key)
    log.info(f"wrapped render: {worker} finished {jid} linked={linked}")
    return jsonify({"ok": True, "url": url, "linked": linked})


@wrapped_render_bp.post("/wrapped/render/jobs/<jid>/fail")
async def fail_job(jid: str):
    if not _authorized():
        return _not_found()
    from services import wrapped_media as wm

    if _parse(jid) is None:
        return jsonify({"error": "bad job id"}), 400
    body = await request.get_json(silent=True) or {}
    worker = str(body.get("worker") or "worker")[:80]
    if not await asyncio.to_thread(wm.holds_lease, _conn(), jid, worker):
        return jsonify({"error": "this job is not yours"}), 409
    outcome = await asyncio.to_thread(wm.mark_failed, _conn(), jid,
                                      str(body.get("error") or "unknown error"))
    log.warning(f"wrapped render: {worker} failed {jid}: {outcome}")
    return jsonify({"ok": True, "status": outcome})


@wrapped_render_bp.get("/wrapped/render/status")
async def render_status():
    if not _authorized():
        return _not_found()
    from services import wrapped_media as wm

    return jsonify({"queues": await asyncio.to_thread(wm.queue_depths, _conn())})
