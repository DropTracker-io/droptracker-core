"""``POST /player/clip`` — the RuneLite plugin's recorder sends a clip.

The body is the clip itself (gzipped JSON); the account comes in the query, as
on ``/load_config``, and is resolved by ``acc_hash`` alone. ``custom=1`` marks a
clip the player asked for with the button, the hotkey or a recording. The
rules are in ``db.player_clips``; a refusal's ``error`` is written for the
player to read. Nothing is converted here.
"""
import asyncio
from datetime import timedelta

from quart import Blueprint, jsonify, request
from quart_rate_limiter import rate_limit

from api.core import get_db_session
from db import player_clips

player_clip_bp = Blueprint("player_clip", __name__)


def _store(acc_hash: str, data: bytes, custom: bool):
    from db.models import Player

    db_session = get_db_session()
    try:
        player = db_session.query(Player).filter(Player.account_hash == acc_hash).first()
        if player is None:
            raise player_clips.ClipError(
                404, "unknown_player", "The DropTracker does not know this account yet.")
        clip_id = player_clips.store_clip(db_session, player, data, custom=custom)
        try:
            from db import clip_videos

            clip_videos.after_upload(db_session, player, clip_id)
        except Exception as exc:  # The clip is safe; only its video is not made.
            db_session.rollback()
            print(f"/player/clip: no video asked for {clip_id}: {type(exc).__name__}: {exc}")
        return clip_id
    finally:
        db_session.close()


@player_clip_bp.post("/player/clip")
@rate_limit(limit=20, period=timedelta(seconds=60))
async def upload_player_clip():
    acc_hash = (request.args.get("acc_hash") or "").strip()
    if acc_hash in ("", "-1", "0"):
        return jsonify({"error": "acc_hash is required"}), 422
    if (request.content_length or 0) > player_clips.MAX_UPLOAD_BYTES:
        return jsonify({"error": "The clip is too large.", "code": "too_large"}), 413
    data = await request.get_data()
    try:
        clip_id = await asyncio.to_thread(
            _store, acc_hash, data, request.args.get("custom") == "1")
    except player_clips.ClipError as refused:
        return jsonify({"error": refused.message, "code": refused.code}), refused.status
    except Exception as exc:
        print(f"/player/clip failed: {type(exc).__name__}: {exc}")
        return jsonify({"error": "The clip could not be saved."}), 500
    return jsonify({"id": clip_id}), 201
