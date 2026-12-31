"""``POST /player/clip`` — the RuneLite plugin's recorder sends a clip.

The body is the clip itself (gzipped JSON); the account comes in the query, as
on ``/load_config``, and is resolved by ``acc_hash`` alone. ``custom=1`` marks a
clip the player asked for with the button, the hotkey or a recording. The
rules are in ``db.player_clips``; a refusal's ``error`` is written for the
player to read. Nothing is converted here.

``POST /player/clips/link`` ``{"player_name", "acc_hash"}`` answers with the
code for a link that opens this account's clips without signing in (``db.clip_access``). In the
body, not the query: the hash must not end up in access logs.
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


def _link(name: str, acc_hash: str) -> str:
    from db import clip_access
    from db.models import Player
    from utils.rsn import pick_player_by_rsn
    from utils.redis import redis_client

    db_session = get_db_session()
    try:
        player = db_session.query(Player).filter(Player.account_hash == acc_hash).first()
        # The same answer for both, so nobody can test which half was right.
        if player is None or pick_player_by_rsn([player], name) is None:
            raise player_clips.ClipError(
                404, "unknown_player", "The DropTracker does not know this account under this name yet. "
                                       "Get a drop or other achievement first, then try again.")
        return clip_access.issue_code(redis_client.client, player.player_id)
    finally:
        db_session.close()


@player_clip_bp.post("/player/clips/link")
@rate_limit(limit=10, period=timedelta(seconds=60))
async def player_clips_link():
    body = await request.get_json(silent=True)
    values = body if isinstance(body, dict) else {}
    name, acc_hash = (str(values.get(k) or "").strip() for k in ("player_name", "acc_hash"))
    if not name or acc_hash in ("", "-1", "0"):
        return jsonify({"error": "player_name and acc_hash are required"}), 422
    try:
        code = await asyncio.to_thread(_link, name[:40], acc_hash[:40])
    except player_clips.ClipError as refused:
        return jsonify({"error": refused.message, "code": refused.code}), refused.status
    except Exception as exc:
        print(f"/player/clips/link failed: {type(exc).__name__}: {exc}")
        return jsonify({"error": "The link could not be made. Try again later."}), 500
    from db.clip_access import CODE_SECONDS

    # The plugin makes the address (droptracker.io/clips/link/{code}) itself, so
    # nothing a server answers can send a player to another website.
    response = jsonify({"code": code, "expires_in": CODE_SECONDS})
    response.headers["Cache-Control"] = "no-store"
    return response, 201
