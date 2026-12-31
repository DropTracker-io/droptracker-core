"""``/clip-render`` — where the rented machines fetch clips and leave videos.

    GET  /clip-render/next?prepare=1&poster=1  200 a job, 204 nothing to do
    GET  /clip-render/prepare/{id}          the recording
    POST /clip-render/prepare/{id}?from=ms  the playable clip made of it
    POST /clip-render/prepare/{id}/failed   why not (?retry=1: not its fault)
    GET  /clip-render/poster/{id}           the recording
    POST /clip-render/poster/{id}           the preview picture made of it (JPEG)
    POST /clip-render/poster/{id}/failed    it did not work
    GET  /clip-render/{id}         the playable clip
    POST /clip-render/{id}         the finished MP4
    POST /clip-render/{id}/failed  why it did not work (plain text)

Every call needs the machines' own key; without it all of them answer 404. A
job may hold nearby players' names and chat, and only the machine that was
given it can read it, while it is being worked on. A job with ``"kind":
"prepare"`` is a recording to make playable (``db.player_clips``), one with
``"kind": "poster"`` a preview picture to draw (``db.clip_posters``), the others
are videos to make (``db.clip_videos``). A worker only gets the kinds it asks for.
"""
import asyncio

from quart import Blueprint, jsonify, request, send_file

from api.core import get_db_session
from db import clip_posters, clip_videos, player_clips
from db.player_clips import ClipError

clip_render_bp = Blueprint("clip_render", __name__, url_prefix="/clip-render")


def _in_session(work, *args):
    db_session = get_db_session()
    try:
        return work(db_session, *args)
    finally:
        db_session.close()


@clip_render_bp.before_request
async def _machines_only():
    allowed = await asyncio.to_thread(clip_videos.key_ok, request.headers.get("Authorization"))
    if not allowed:
        return jsonify({"error": "Not found"}), 404


@clip_render_bp.get("/next")
async def next_job():
    job = None
    if request.args.get("prepare"):  # First: someone may be waiting to watch it.
        job = await asyncio.to_thread(player_clips.take_conversion)
        job = job and {"kind": "prepare", **job}
    job = job or await asyncio.to_thread(_in_session, clip_videos.claim)
    if job is None and request.args.get("poster"):  # Last: nobody waits for these.
        job = await asyncio.to_thread(_in_session, clip_posters.claim)
        job = job and {"kind": "poster", **job}
    return jsonify(job) if job else ("", 204)


@clip_render_bp.get("/prepare/<name>")
async def recording(name: str):
    path = await asyncio.to_thread(player_clips.conversion_source, name)
    if path is None:
        return jsonify({"error": "Not found"}), 404
    response = await send_file(path, mimetype="application/gzip")
    response.headers["Cache-Control"] = "private, no-store"
    return response


@clip_render_bp.post("/prepare/<name>")
async def prepared(name: str):
    if (request.content_length or 0) > player_clips.MAX_BUNDLE_BYTES:
        return jsonify({"error": "The clip is too large."}), 413
    bundle = await request.get_data()
    start = request.args.get("from", 0, type=int)
    try:
        await asyncio.to_thread(player_clips.finish_conversion, name, bundle, start)
    except ClipError as refused:
        return jsonify({"error": refused.message}), refused.status
    return jsonify({"ok": True})


@clip_render_bp.post("/prepare/<name>/failed")
async def not_prepared(name: str):
    if await asyncio.to_thread(player_clips.conversion_source, name) is None:
        return jsonify({"error": "Not found"}), 404
    reason = " ".join((await request.get_data())[:2000].decode("utf-8", "replace").split())
    await asyncio.to_thread(lambda: player_clips.fail_conversion(
        name, reason or "the converter could not read it", retry=bool(request.args.get("retry"))))
    return jsonify({"ok": True})


@clip_render_bp.get("/poster/<clip_id>")
async def poster_recording(clip_id: str):
    path = await asyncio.to_thread(_in_session, clip_posters.source, clip_id)
    if path is None:
        return jsonify({"error": "Not found"}), 404
    response = await send_file(path, mimetype="application/gzip")
    response.headers["Cache-Control"] = "private, no-store"
    return response


@clip_render_bp.post("/poster/<clip_id>")
async def poster_made(clip_id: str):
    if (request.content_length or 0) > clip_posters.MAX_BYTES:
        return jsonify({"error": "The picture is too large."}), 413
    picture = await request.get_data()
    try:
        await asyncio.to_thread(_in_session, clip_posters.finish, clip_id, picture)
    except ClipError as refused:
        return jsonify({"error": refused.message}), refused.status
    return jsonify({"ok": True})


@clip_render_bp.post("/poster/<clip_id>/failed")
async def poster_failed(clip_id: str):
    reason = " ".join((await request.get_data())[:300].decode("utf-8", "replace").split())
    print(f"clip-render: no picture of {clip_id[:23]!r}: {reason}")
    await asyncio.to_thread(_in_session, clip_posters.failed, clip_id)
    return jsonify({"ok": True})


@clip_render_bp.get("/<int:render_id>")
async def job_clip(render_id: int):
    path = await asyncio.to_thread(_in_session, clip_videos.job_bundle, render_id)
    if path is None:
        return jsonify({"error": "Not found"}), 404
    response = await send_file(path, mimetype="application/gzip")
    response.headers["Cache-Control"] = "private, no-store"
    return response


@clip_render_bp.post("/<int:render_id>")
async def job_done(render_id: int):
    if (request.content_length or 0) > clip_videos.MAX_VIDEO_BYTES:
        return jsonify({"error": "The video is too large."}), 413
    video = await request.get_data()
    try:
        await asyncio.to_thread(_in_session, clip_videos.finish, render_id, video)
    except ClipError as refused:
        return jsonify({"error": refused.message}), refused.status
    return jsonify({"ok": True})


@clip_render_bp.post("/<int:render_id>/failed")
async def job_failed(render_id: int):
    reason = (await request.get_data())[:2000].decode("utf-8", "replace")
    await asyncio.to_thread(_in_session, clip_videos.job_failed, render_id, reason)
    return jsonify({"ok": True})
