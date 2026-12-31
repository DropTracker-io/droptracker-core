"""``POST /player/model`` — accept the plugin's character model upload, and
``POST /player/model/check`` — answer whether we already hold one.
``GET/DELETE /player/model/pin`` says whether the player chose the outfit on
their profile, and lets the profile follow what they wear again.

Stores one binary glTF per outfit fingerprint (written here from the plugin's
mesh by services/player_model_mesh.py since plugin 6.1.15). Repeat uploads of an outfit we
already hold are answered without touching the disk, which used to be the
common case: the plugin remembered a single fingerprint, so a player
alternating between two outfits re-sent one of them on every switch.

Measured 2026-09-14: ~264k uploads a day, of which only ~16-24% were outfits we
did not have. The other four in five arrived as a 53 KB (median) model we
already had, read off the player's connection and thrown away — and each one
cost the client a mesh export on its game thread. The check endpoint is the fix:
the plugin asks first with a ~200-byte request and only exports and uploads on a
miss. Answering it also tells us which outfit the player is *wearing*, which is
the one thing the wasteful re-upload did usefully — so the profile still follows
a player switching back into gear we already hold.

The uploaded bytes are attacker-controlled and are later handed to a browser to
render, so they are validated structurally before anything is written — see
``services/player_model.py``.
"""
import asyncio
from datetime import timedelta

from quart import Blueprint, jsonify, request
from quart_rate_limiter import rate_limit

from api.core import get_db_session
from db.models import PersonalBestEntry, PersonalBestLoadout, Player, PlayerState

player_model_bp = Blueprint("player_model", __name__)

# Generous ceiling on the whole multipart body; the per-file cap is enforced by
# the validator, which knows what a real model looks like.
_MAX_UPLOAD_BYTES = 10 * 1024 * 1024

# Carries the prune's protected-fingerprint set from the store thread to the
# background follow-up. Popped before the result is serialised: it is not part
# of the response, and a frozenset would not survive jsonify anyway.
_PROTECT_KEY = "_protect"

# Strong references to fire-and-forget re-render tasks; the loop only holds
# weak ones, and a task nobody references can be collected mid-render.
_BG_TASKS: set = set()


@player_model_bp.post("/player/model")
async def upload_player_model():
    if not (request.content_type or "").startswith("multipart/form-data"):
        return jsonify({"error": "multipart/form-data required"}), 415

    content_length = request.content_length or 0
    if content_length > _MAX_UPLOAD_BYTES:
        return jsonify({"error": "Upload too large"}), 413

    form = await request.form
    files = await request.files

    acc_hash = (form.get("acc_hash") or "").strip()
    fingerprint = (form.get("fingerprint") or "").strip().lower()
    if not acc_hash or not fingerprint:
        return jsonify({"error": "acc_hash and fingerprint are required"}), 422

    # The plugin's "Send Player Model" button: the player chose this outfit
    # for their profile, so record it as pinned rather than merely current.
    pin = (form.get("pin") or "").strip() in ("1", "true")

    # 6.1.15+ sends the mesh ("mesh"/"pet_mesh") and the glTF is written here;
    # 6.1.28+ sends the game model itself in the same fields, and the mesh is
    # built here too. Older plugins send the finished glTF ("model"/"pet_model").
    mesh_file, model_file = files.get("mesh"), files.get("model")
    if mesh_file is None and model_file is None:
        return jsonify({"error": "model file is required"}), 422
    pet_mesh, pet_file = files.get("pet_mesh"), files.get("pet_model")
    if mesh_file is not None:
        from services.player_model_mesh import MeshError, convert

        try:
            model_bytes = await asyncio.to_thread(convert, mesh_file.read(), "player")
        except MeshError:
            return jsonify({"accepted": False, "reason": "invalid_model"}), 422
        try:
            pet_bytes = await asyncio.to_thread(convert, pet_mesh.read(), "pet") if pet_mesh is not None else None
        except MeshError:
            pet_bytes = None  # the pet is optional; never lose the player's model over it
    else:
        model_bytes = model_file.read()
        pet_bytes = pet_file.read() if pet_file is not None else None

    try:
        result = await asyncio.to_thread(
            _store, acc_hash, fingerprint, model_bytes, pet_bytes, pin
        )
    except Exception as exc:
        print(f"/player/model failed: {exc}")
        return jsonify({"error": "Could not store model"}), 500

    if result is None:
        # Same shape as /state/sync: an account we do not know about is not an
        # error the client can act on, so do not make it look like one.
        return jsonify({"accepted": False, "reason": "unknown_player"}), 202
    if result is False:
        return jsonify({"accepted": False, "reason": "invalid_model"}), 422

    # Everything a stored upload still owes — pruning the player's older
    # outfits and pre-rendering the gear image — happens after the response.
    # The client has nothing to do with either, and the personal-best
    # notification path must never wait on a multi-second screenshot.
    protect = result.pop(_PROTECT_KEY, frozenset())
    if result.get("stored") and result.get("player_id"):
        asyncio.create_task(
            _finish_in_background(result["player_id"], fingerprint, protect)
        )

    return jsonify({"accepted": True, **result}), 200


@player_model_bp.post("/player/model/check")
async def check_player_model():
    """Do we already hold this outfit? Answered before the client exports one.

    Cheap by construction: a Redis-cached existence check and, at most, one
    ``player_state`` write. It is deliberately not an upload — a client that
    gets anything other than a clear yes should fall back to sending the model,
    because a wrong "yes" would silently cost us the outfit.
    """
    data = await request.get_json(silent=True) or {}
    acc_hash = str(data.get("acc_hash") or "").strip()
    fingerprint = str(data.get("fingerprint") or "").strip().lower()
    if not acc_hash or not fingerprint:
        return jsonify({"error": "acc_hash and fingerprint are required"}), 422

    loop = asyncio.get_running_loop()

    def render_later(player_id, fp):
        # Called from the worker thread; the render is a coroutine on the loop.
        def spawn():
            task = asyncio.ensure_future(_render_if_missing(player_id, fp))
            _BG_TASKS.add(task)
            task.add_done_callback(_BG_TASKS.discard)

        loop.call_soon_threadsafe(spawn)

    try:
        result = await asyncio.to_thread(
            _check, acc_hash, fingerprint, on_missing_render=render_later)
    except Exception as exc:
        print(f"/player/model/check failed: {exc}")
        # Not an error the client can act on: answering "we have nothing" makes
        # it upload, which is the behaviour it had before this endpoint existed.
        return jsonify({"accepted": True, "has_model": False, "has_pet": False}), 200

    if result is None:
        return jsonify({"accepted": False, "reason": "unknown_player"}), 202
    return jsonify({"accepted": True, **result}), 200


@player_model_bp.route("/player/model/pin", methods=["GET", "DELETE"])
@rate_limit(limit=30, period=timedelta(seconds=60))
async def pinned_model():
    """Is the profile held on an outfit the player sent? DELETE lets it go.

    Both answer ``{"pinned": bool}`` as it now stands. An account we do not
    know has nothing pinned, and releasing nothing is fine.
    """
    acc_hash = (request.args.get("acc_hash") or "").strip()
    if not acc_hash:
        return jsonify({"error": "acc_hash is required"}), 422
    try:
        pinned = await asyncio.to_thread(_pinned, acc_hash, request.method == "DELETE")
    except Exception as exc:
        print(f"/player/model/pin failed: {exc}")
        return jsonify({"error": "Internal error"}), 500
    return jsonify({"pinned": pinned}), 200


def _pinned(acc_hash, release=False):
    from services.player_model import model_exists

    db_session = get_db_session()
    try:
        player = (
            db_session.query(Player).filter(Player.account_hash == acc_hash).first()
        )
        state = player and (
            db_session.query(PlayerState)
            .filter(PlayerState.player_id == player.player_id)
            .first()
        )
        if not state or not state.pinned_model_fingerprint:
            return False
        if release:
            # As on the website (web_api/routes/me.py): only the pin goes, the
            # ordinary prune decides about the file.
            state.pinned_model_fingerprint = None
            db_session.commit()
            return False
        # A profile ignores a pin whose file is gone (web_api/routes/profiles.py).
        return model_exists(player.player_id, state.pinned_model_fingerprint)
    except Exception:
        db_session.rollback()
        raise
    finally:
        db_session.close()


def _check(acc_hash, fingerprint, on_missing_render=None):
    """``on_missing_render(player_id, fingerprint)`` is called when the
    player switches into a held outfit whose picture we no longer have."""
    from services.player_model import is_valid_fingerprint, model_exists

    if not is_valid_fingerprint(fingerprint):
        return {"has_model": False, "has_pet": False}

    db_session = get_db_session()
    try:
        player = (
            db_session.query(Player).filter(Player.account_hash == acc_hash).first()
        )
        if player is None:
            return None
        player_id = player.player_id

        has_model = model_exists(player_id, fingerprint)
        # Only worth asking when we hold the outfit at all; a pet model cannot
        # exist without one, and this is the hot path.
        has_pet = model_exists(player_id, fingerprint, pet=True) if has_model else False

        if has_model:
            state = (
                db_session.query(PlayerState)
                .filter(PlayerState.player_id == player_id)
                .first()
            )
            if state is None:
                state = PlayerState(player_id=player_id)
                db_session.add(state)
            # Written only on a change: a player standing in the same gear asks
            # this repeatedly, and an unconditional commit would turn every one
            # of those into a write.
            if state.model_fingerprint != fingerprint:
                state.model_fingerprint = fingerprint
                db_session.commit()
                # Renders age out after a few days (scripts/prune_gear_renders)
                # while the model is kept far longer, so an outfit worn again
                # after a gap is held without a picture. This is the only path
                # a re-worn outfit takes, so it is where the picture comes back.
                # Checked only on a change: it is a Redis hit when the render
                # exists and a HEAD when it does not.
                if on_missing_render is not None:
                    from services.gear_image import image_exists

                    if not image_exists(player_id, fingerprint):
                        on_missing_render(player_id, fingerprint)

        return {"has_model": has_model, "has_pet": has_pet}
    except Exception:
        db_session.rollback()
        raise
    finally:
        db_session.close()


async def _render_if_missing(player_id: int, fingerprint: str) -> None:
    """Re-render a held outfit whose picture aged out, at most once an hour.

    The hourly lock is what stops a model the renderer cannot draw from being
    retried on every outfit change; ``render_gear_image`` itself is a no-op
    when the picture already exists.
    """
    try:
        from utils.redis import RedisClient

        r = RedisClient().client
        if not r.set(f"gear:rerender:{int(player_id)}:{fingerprint}", "1",
                     nx=True, ex=3600):
            return
    except Exception:
        pass  # no Redis: render anyway, the exists-check still short-circuits
    try:
        from services.gear_render_queue import enqueue

        await enqueue(player_id, fingerprint)
    except Exception as exc:
        print(f"Re-render of gear image failed for player {player_id}: {exc}")


async def _finish_in_background(player_id: int, fingerprint: str,
                                protect: frozenset = frozenset()) -> None:
    """Post-upload work the client has no reason to wait for.

    The prune is a B2 LIST plus a DELETE or two per evicted outfit; run inside
    the request it was the largest single share of a stored upload's ~1s
    (2026-09-03 journal: ~74k stored uploads/day, nearly all of the slow
    ``POST /player/model`` lines). The render is a chromium screenshot.

    The two steps fail independently: a broken prune must not cost the
    picture, and a failed render must not leave the directory growing.
    """
    try:
        from services.player_model import prune_old_models

        await asyncio.to_thread(prune_old_models, player_id, protect=protect)
    except Exception as exc:
        print(f"Background model prune failed for player {player_id}: {exc}")
    try:
        # Queued, not drawn here: renders arrive in bursts (a game-update login
        # wave) far faster than the box can draw them, and the queue absorbs
        # that instead of dropping them (services/gear_render_queue).
        from services.gear_render_queue import enqueue

        await enqueue(player_id, fingerprint)
    except Exception as exc:
        print(f"Background gear render failed for player {player_id}: {exc}")


def _protected_fingerprints(db_session, player_id, pinned_fingerprint):
    """Outfits the prune must keep for this player, whatever their age.

    The pinned profile outfit is a promise to the player. So is every outfit
    a personal best was set in: the leaderboards render that model for as
    long as the time stands, and "what did you wear for that record" is not
    something outfit churn should be able to erase. Bounded by the player's
    personal-best rows (one per boss and team size), so the set stays small.

    Best-effort on the personal-best half: losing that protection costs at
    most an old outfit's model, while failing the upload would cost the new
    one.
    """
    keep = set()
    if pinned_fingerprint:
        keep.add(pinned_fingerprint)
    try:
        rows = (
            db_session.query(PersonalBestLoadout.model_fingerprint)
            .join(PersonalBestEntry, PersonalBestEntry.id == PersonalBestLoadout.pb_id)
            .filter(
                PersonalBestEntry.player_id == player_id,
                PersonalBestLoadout.model_fingerprint.isnot(None),
            )
            .all()
        )
        keep.update(fp for (fp,) in rows if fp)
    except Exception as exc:
        print(f"Could not load personal-best outfits for player {player_id}: {exc}")
    return frozenset(keep)


def _store(acc_hash, fingerprint, model_bytes, pet_bytes, pin=False):
    from services.player_model import (
        is_valid_fingerprint,
        model_exists,
        model_url,
        store_model,
    )

    if not is_valid_fingerprint(fingerprint):
        return False

    db_session = get_db_session()
    try:
        player = (
            db_session.query(Player).filter(Player.account_hash == acc_hash).first()
        )
        if player is None:
            return None
        player_id = player.player_id

        state = (
            db_session.query(PlayerState)
            .filter(PlayerState.player_id == player_id)
            .first()
        )

        if model_exists(player_id, fingerprint):
            # An outfit we already hold is a no-op for the disk — but a pin of
            # it is still news: the player just chose it for their profile.
            if pin:
                if state is None:
                    state = PlayerState(player_id=player_id)
                    db_session.add(state)
                state.model_fingerprint = fingerprint
                state.pinned_model_fingerprint = fingerprint
                db_session.commit()
            # So is a pet we lack: the fingerprint covers the outfit, not the
            # follower, and an outfit first worn without a pet is stored
            # without one. A pet already stored is kept as it is, because
            # browsers and the CDN cache that file as immutable.
            if pet_bytes and not model_exists(player_id, fingerprint, pet=True):
                store_model(player_id, fingerprint, pet_bytes, pet=True)
            return {"stored": False, "player_id": player_id, "pinned": pin,
                    "url": model_url(player_id, fingerprint)}

        url = store_model(player_id, fingerprint, model_bytes)
        if url is None:
            return False

        if pet_bytes:
            # A bad pet model must not fail an otherwise good upload.
            store_model(player_id, fingerprint, pet_bytes, pet=True)

        # Record which outfit is current so the renderer knows what to draw
        # without listing the directory.
        if state is None:
            state = PlayerState(player_id=player_id)
            db_session.add(state)
        state.model_fingerprint = fingerprint
        if pin:
            state.pinned_model_fingerprint = fingerprint
        pinned_fingerprint = state.pinned_model_fingerprint
        db_session.commit()

        # The prune itself runs after the response (_finish_in_background);
        # the protected set is decided here, while the session is in hand.
        protect = _protected_fingerprints(db_session, player_id, pinned_fingerprint)
        return {"stored": True, "player_id": player_id, "url": url,
                "pinned": pin, _PROTECT_KEY: protect}
    except Exception:
        db_session.rollback()
        raise
    finally:
        db_session.close()
