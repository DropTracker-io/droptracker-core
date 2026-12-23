"""Year-end Wrapped reads.

  GET /api/v1/wrapped/{year}/players/{player_id}   one player's story
  GET /api/v1/wrapped/{year}/groups/{group_id}     one clan's story
  GET /api/v1/wrapped/{year}/me                    the signed-in user's accounts
                                                   and their clans' stories

**Preview gate.** Until a year is launched, stories are visible only to site
staff and to the internal render token (the capture pages the GIF and video
renderers screenshot). Launch is a switch, not a deploy: set the Redis key
``wrapped:public:{year}`` to ``1`` or list the year in ``WRAPPED_PUBLIC_YEARS``.
A gated story answers 404, not 403, so the preview does not reveal who has
one.

Like the monthly recaps, a story is generated on first view when it is
missing (a few seconds; one compute per story thanks to the lock) and stored
from then on. Privacy is enforced when the story is built: hidden players get
none.

The raw ``luck_lines`` are internal (the batch uses them to recalibrate) and
are stripped from every response.
"""
from __future__ import annotations

import asyncio
import json
import os
from datetime import date

from quart import Blueprint, jsonify

from web_api.common import abort_problem, db_session, with_cache_headers
from web_api.deps import (
    assert_group_admin,
    current_user_id,
    is_superadmin,
    json_body,
    load_user,
    manageable_guild_ids,
    optional_user_id,
    render_token_authorized,
)

wrapped_bp = Blueprint("v1_wrapped", __name__)

_GEN_LOCK_SECONDS = 120
_MISS_TTL_SECONDS = 6 * 3600
_LOCK_POLL_SECONDS = 0.5
_LOCK_POLL_TRIES = 20
_PUBLIC_CACHE_SECONDS = 600
# Years a story can exist for. 2026 is the first Wrapped; the data before it
# is too thin (no luck lines, no character models) to tell this story.
_FIRST_YEAR = 2026


def _redis():
    try:
        from web_api.common import _rc

        return _rc()
    except Exception:
        return None


def wrapped_public(year: int) -> bool:
    listed = {y.strip() for y in os.environ.get("WRAPPED_PUBLIC_YEARS", "").split(",")}
    if str(year) in listed:
        return True
    conn = _redis()
    if conn is None:
        return False
    try:
        return (conn.get(f"wrapped:public:{year}") or b"") in (b"1", "1")
    except Exception:
        return False


def wrapped_designer_open(year: int) -> bool:
    """Clan admins may design their clan's story before the stories go public:
    the year listed in ``WRAPPED_DESIGNER_YEARS`` or ``wrapped:designer:{year}``
    set to ``1`` (public implies open). Story pages stay staff-only until
    :func:`wrapped_public`."""
    if wrapped_public(year):
        return True
    listed = {y.strip() for y in os.environ.get("WRAPPED_DESIGNER_YEARS", "").split(",")}
    if str(year) in listed:
        return True
    conn = _redis()
    if conn is None:
        return False
    try:
        return (conn.get(f"wrapped:designer:{year}") or b"") in (b"1", "1")
    except Exception:
        return False


def _viewer_is_staff() -> bool:
    uid = optional_user_id()
    if uid is None:
        return False
    with db_session() as s:
        return is_superadmin(load_user(s, uid))


def _can_view(year: int) -> bool:
    if render_token_authorized():
        return True
    if wrapped_public(year):
        return True
    return _viewer_is_staff()


def _valid_year(year: int) -> bool:
    return _FIRST_YEAR <= year <= date.today().year


def _public(payload: dict) -> dict:
    return {k: v for k, v in payload.items() if k != "luck_lines"}


def _read(player_id: int, year: int):
    from services.wrapped import load_wrapped

    with db_session() as s:
        return load_wrapped(s, player_id, year)


def _generate(player_id: int, year: int):
    from services.wrapped import compute_player_wrapped, save_wrapped
    from scripts.generate_wrapped import default_through

    with db_session() as s:
        payload = compute_player_wrapped(
            s, player_id, year, through=default_through(year)
        )
        if payload is None:
            return None
        save_wrapped(s, player_id, year, payload)
        s.commit()
        return payload


def _respond(payload: dict, public: bool):
    resp = jsonify(_public(payload))
    if public:
        return with_cache_headers(resp, _PUBLIC_CACHE_SECONDS)
    # Preview responses must never sit in a shared cache.
    resp.headers["Cache-Control"] = "private, no-store"
    return resp


@wrapped_bp.get("/wrapped/<int:year>/players/<int:player_id>")
async def get_player_wrapped(year: int, player_id: int):
    return await _serve(year, player_id, "player", _read, _generate)


def _read_group(group_id: int, year: int):
    from services.wrapped_group import load_group_wrapped

    with db_session() as s:
        return load_group_wrapped(s, group_id, year)


def _generate_group(group_id: int, year: int):
    from services.recap import RosterTooLarge
    from services.wrapped_group import compute_group_wrapped, save_group_wrapped
    from scripts.generate_wrapped import default_through

    with db_session() as s:
        try:
            payload = compute_group_wrapped(s, group_id, year, through=default_through(year))
        except RosterTooLarge:
            return None
        if payload is None:
            return None
        # The annual clan rank is set by the batch across every clan; a story
        # made on first view goes without one until the next batch.
        save_group_wrapped(s, group_id, year, payload)
        s.commit()
        return payload


def _with_design(payload: dict | None, group_id: int, year: int) -> dict | None:
    """The stored story plus the clan's design and soundtrack, which the
    website applies when it draws the story (services/wrapped_design.py)."""
    if payload is None:
        return None
    from services import wrapped_design, wrapped_music

    with db_session() as s:
        design = wrapped_design.load(s, group_id, year)
    slug = wrapped_design.music_slug(design)
    track = next((t for t in wrapped_music.catalogue() if t["slug"] == slug), None) if slug else None
    return {**payload, "design": design, "music": track}


def _read_group_designed(group_id: int, year: int):
    return _with_design(_read_group(group_id, year), group_id, year)


def _generate_group_designed(group_id: int, year: int):
    return _with_design(_generate_group(group_id, year), group_id, year)


@wrapped_bp.get("/wrapped/<int:year>/groups/<int:group_id>")
async def get_group_wrapped(year: int, group_id: int):
    return await _serve(year, group_id, "group", _read_group_designed, _generate_group_designed)


def teaser(payload: dict | None) -> dict:
    """What a profile or clan page needs to point at a story: whether there is
    one, and a line or two from it. Pure, for tests."""
    if not payload:
        return {"exists": False}
    facts = payload.get("facts") or {}
    loot = facts.get("loot") or {}
    media = payload.get("media") or {}
    return {
        "exists": True,
        "year": payload.get("year"),
        "name": (payload.get("subject") or {}).get("name"),
        "total_loot": int(loot.get("total") or 0),
        "persona": (facts.get("persona") or {}).get("title"),
        "gif_url": (media.get("gif") or {}).get("url"),
    }


async def _serve_teaser(year: int, subject_id: int, read, *, hidden_check: bool):
    """Read-only, never builds a story (a profile view must not start a
    multi-second compute). No story, or not visible yet = ``exists: false``."""
    if not _valid_year(year):
        return jsonify({"exists": False})
    public = await asyncio.to_thread(wrapped_public, year)
    if not public and not await asyncio.to_thread(_can_view, year):
        resp = jsonify({"exists": False})
        resp.headers["Cache-Control"] = "private, no-store"
        return resp
    if hidden_check:
        from web_api.common import hidden_player_ids

        try:
            hidden = await asyncio.to_thread(hidden_player_ids)
        except Exception:
            hidden = None
        if hidden is None or subject_id in hidden:
            return jsonify({"exists": False})
    payload = await asyncio.to_thread(read, subject_id, year)
    resp = jsonify(teaser(payload))
    if public:
        return with_cache_headers(resp, _PUBLIC_CACHE_SECONDS)
    resp.headers["Cache-Control"] = "private, no-store"
    return resp


@wrapped_bp.get("/wrapped/<int:year>/players/<int:player_id>/teaser")
async def get_player_wrapped_teaser(year: int, player_id: int):
    return await _serve_teaser(year, player_id, _read, hidden_check=True)


@wrapped_bp.get("/wrapped/<int:year>/groups/<int:group_id>/teaser")
async def get_group_wrapped_teaser(year: int, group_id: int):
    return await _serve_teaser(year, group_id, _read_group, hidden_check=False)


async def _serve(year: int, subject_id: int, kind: str, read, generate):
    """Stored story, or generated on first view under a lock. ``kind`` keys
    the lock and miss markers so a clan and a player never share one."""
    noun = "that player" if kind == "player" else "that clan"
    if not _valid_year(year):
        return abort_problem(404, "No Wrapped for that year")
    public = await asyncio.to_thread(wrapped_public, year)
    allowed = public or await asyncio.to_thread(_can_view, year)
    if not allowed:
        return abort_problem(404, f"No Wrapped for {noun}")

    payload = await asyncio.to_thread(read, subject_id, year)
    if payload is not None:
        return _respond(payload, public)

    conn = _redis()
    tag = "" if kind == "player" else "g"
    miss_key = f"wrapped:nocard:{year}:{tag}{subject_id}"
    lock_key = f"wrapped:gen:{year}:{tag}{subject_id}"
    if conn is not None:
        try:
            if conn.get(miss_key):
                return abort_problem(404, f"No Wrapped for {noun}")
            got_lock = bool(conn.set(lock_key, "1", nx=True, ex=_GEN_LOCK_SECONDS))
        except Exception:
            conn, got_lock = None, True
    else:
        got_lock = True

    if not got_lock:
        for _ in range(_LOCK_POLL_TRIES):
            await asyncio.sleep(_LOCK_POLL_SECONDS)
            payload = await asyncio.to_thread(read, subject_id, year)
            if payload is not None:
                return _respond(payload, public)
        return abort_problem(503, "Wrapped is still being prepared, try again shortly")

    try:
        payload = await asyncio.to_thread(generate, subject_id, year)
    except Exception:
        from db.app_logger import AppLogger

        AppLogger().log(
            log_type="error",
            data=f"wrapped generation failed for {kind} {subject_id} {year}",
            app_name="web_api",
            description=f"get_{kind}_wrapped",
        )
        return abort_problem(500, "Wrapped could not be generated")
    finally:
        if conn is not None:
            try:
                conn.delete(lock_key)
            except Exception:
                pass

    if payload is None:
        if conn is not None:
            try:
                conn.set(miss_key, "1", ex=_MISS_TTL_SECONDS)
            except Exception:
                pass
        return abort_problem(404, f"No Wrapped for {noun}")
    return _respond(payload, public)


def _my_accounts(user_id: int, year: int) -> dict:
    from sqlalchemy import text

    with db_session() as s:
        user = load_user(s, user_id)
        rows = s.execute(
            text(
                "SELECT p.player_id, p.player_name, r.id IS NOT NULL "
                "FROM players p "
                "LEFT JOIN recap_snapshots r ON r.scope = 'wrapped' "
                "  AND r.subject_id = p.player_id AND r.period = :period "
                "WHERE p.user_id = :uid ORDER BY p.player_name"
            ),
            {"uid": user_id, "period": str(year)},
        ).fetchall()
        clans = s.execute(
            text(
                "SELECT DISTINCT g.group_id, g.group_name, g.icon_url "
                "FROM players p "
                "JOIN user_group_association uga ON uga.player_id = p.player_id "
                "JOIN `groups` g ON g.group_id = uga.group_id "
                "JOIN recap_snapshots r ON r.scope = 'group_wrapped' "
                "  AND r.subject_id = g.group_id AND r.period = :period "
                "WHERE p.user_id = :uid ORDER BY g.group_name"
            ),
            {"uid": user_id, "period": str(year)},
        ).fetchall()
        return {
            "year": year,
            "public": wrapped_public(year),
            "staff": is_superadmin(user),
            "accounts": [
                {"player_id": int(pid), "name": name, "ready": bool(ready)}
                for pid, name, ready in rows
            ],
            # Only clans whose story is already made: a clan story is a batch
            # product, and listing one would start a compute on click.
            "clans": [
                {"group_id": int(gid), "name": name, "icon_url": icon}
                for gid, name, icon in clans
            ],
        }


@wrapped_bp.get("/wrapped/<int:year>/me")
async def get_my_wrapped(year: int):
    if not _valid_year(year):
        return abort_problem(404, "No Wrapped for that year")
    uid = optional_user_id()
    if uid is None:
        return abort_problem(401, "Sign in to see your Wrapped")
    out = await asyncio.to_thread(_my_accounts, uid, year)
    if not out["public"] and not out["staff"]:
        return abort_problem(404, "No Wrapped for that year")
    resp = jsonify(out)
    resp.headers["Cache-Control"] = "private, no-store"
    return resp


# --------------------------------------------------------------------------- #
# Media: the GIF teaser and the video (services/wrapped_media.py)
# --------------------------------------------------------------------------- #

# On-demand renders a person may ask for per day, across all their accounts.
# Each is a real render on a real machine; the cap only stops a loop.
_MEDIA_REQUESTS_PER_DAY = 10


def _media_access(user_id: int | None, player_id: int) -> tuple[bool, bool]:
    """(signed-in user owns this account, user is staff)."""
    if user_id is None:
        return False, False
    from sqlalchemy import text

    with db_session() as s:
        owner = s.execute(
            text("SELECT user_id FROM players WHERE player_id = :pid"), {"pid": player_id}
        ).scalar()
        staff = is_superadmin(load_user(s, user_id))
    # user_id 0 is a real account: compare, never truth-test.
    return owner is not None and int(owner) == int(user_id), staff


def _media_state(year: int, player_id, read=None) -> dict:
    """``player_id`` is a player id, or ``"g7"`` for a clan (with its reader)."""
    from services import wrapped_media as wm

    conn = _redis()
    jobs = wm.status(conn, year, player_id) if conn is not None else {}
    if read is None:
        stored = (_read(player_id, year) or {}).get("media") or {}
    else:
        stored = (read() or {}).get("media") or {}
    out = {}
    for kind in wm.KINDS:
        if kind in stored:
            out[kind] = {"status": "done", "url": stored[kind].get("url")}
        elif kind in jobs and jobs[kind]["status"] != "done":
            # A "done" job whose file the story no longer links was made for
            # an older version of the story: offer a fresh one.
            out[kind] = {"status": jobs[kind]["status"]}
    return out


@wrapped_bp.get("/wrapped/<int:year>/players/<int:player_id>/media")
async def get_wrapped_media(year: int, player_id: int):
    if not _valid_year(year):
        return abort_problem(404, "No Wrapped for that year")
    if not await asyncio.to_thread(_can_view, year):
        return abort_problem(404, "No Wrapped for that player")
    uid = optional_user_id()
    owns, staff = await asyncio.to_thread(_media_access, uid, player_id)
    state = await asyncio.to_thread(_media_state, year, player_id)
    resp = jsonify({"media": state, "can_request": owns or staff})
    resp.headers["Cache-Control"] = "private, no-store"
    return resp


@wrapped_bp.post("/wrapped/<int:year>/players/<int:player_id>/media/<kind>")
async def request_wrapped_media(year: int, player_id: int, kind: str):
    from services import wrapped_media as wm

    if not _valid_year(year) or kind not in wm.KINDS:
        return abort_problem(404, "No Wrapped for that player")
    uid = optional_user_id()
    if uid is None:
        return abort_problem(401, "Sign in to make your Wrapped video")
    if not await asyncio.to_thread(_can_view, year):
        return abort_problem(404, "No Wrapped for that player")
    owns, staff = await asyncio.to_thread(_media_access, uid, player_id)
    if not (owns or staff):
        return abort_problem(403, "Only the account's owner can ask for its video")
    if await asyncio.to_thread(_read, player_id, year) is None:
        return abort_problem(409, "Open your Wrapped first, then ask for the video")

    conn = _redis()
    if conn is None:
        return abort_problem(503, "Try again shortly")
    state = await asyncio.to_thread(_media_state, year, player_id)
    current = state.get(kind, {}).get("status")
    if current == "done":
        return jsonify({"media": state})
    if current in ("queued", "rendering"):
        # Already coming; a batch job someone now asks for moves to the front.
        await asyncio.to_thread(wm.enqueue, conn, year, player_id, kind,
                                priority="hi", requested_by=uid)
        return jsonify({"media": await asyncio.to_thread(_media_state, year, player_id)})

    if not staff:
        day_key = f"wrapped:media:req:{uid}:{date.today().isoformat()}"
        used = conn.incr(day_key)
        if used == 1:
            conn.expire(day_key, 2 * 86400)
        if used > _MEDIA_REQUESTS_PER_DAY:
            return abort_problem(429, "That's plenty for today, try again tomorrow")

    # force: a "done" job whose file the story no longer links (see
    # _media_state) must render again.
    await asyncio.to_thread(wm.enqueue, conn, year, player_id, kind,
                            priority="hi", requested_by=uid, force=True)
    resp = jsonify({"media": await asyncio.to_thread(_media_state, year, player_id)})
    resp.headers["Cache-Control"] = "private, no-store"
    return resp


def _viewer_staff(user_id: int | None) -> bool:
    if user_id is None:
        return False
    with db_session() as s:
        return bool(is_superadmin(load_user(s, user_id)))


@wrapped_bp.get("/wrapped/<int:year>/groups/<int:group_id>/media")
async def get_group_wrapped_media(year: int, group_id: int):
    if not _valid_year(year):
        return abort_problem(404, "No Wrapped for that year")
    if not await asyncio.to_thread(_can_view, year):
        return abort_problem(404, "No Wrapped for that clan")
    staff = await asyncio.to_thread(_viewer_staff, optional_user_id())
    state = await asyncio.to_thread(_media_state, year, f"g{group_id}",
                                    lambda: _read_group(group_id, year))
    resp = jsonify({"media": state, "can_request": staff})
    resp.headers["Cache-Control"] = "private, no-store"
    return resp


@wrapped_bp.post("/wrapped/<int:year>/groups/<int:group_id>/media/<kind>")
async def request_group_wrapped_media(year: int, group_id: int, kind: str):
    """Staff only while clan stories are being finalized."""
    from services import wrapped_media as wm

    if not _valid_year(year) or kind not in wm.KINDS:
        return abort_problem(404, "No Wrapped for that clan")
    uid = optional_user_id()
    if uid is None:
        return abort_problem(401, "Sign in first")
    if not await asyncio.to_thread(_viewer_staff, uid):
        return abort_problem(403, "Clan videos aren't open yet")
    if await asyncio.to_thread(_read_group, group_id, year) is None:
        return abort_problem(409, "Open the clan's Wrapped first, then ask for the video")
    conn = _redis()
    if conn is None:
        return abort_problem(503, "Try again shortly")
    subject = f"g{group_id}"
    read = lambda: _read_group(group_id, year)  # noqa: E731
    state = await asyncio.to_thread(_media_state, year, subject, read)
    if state.get(kind, {}).get("status") != "done":
        await asyncio.to_thread(wm.enqueue, conn, year, subject, kind, priority="hi",
                                requested_by=uid,
                                force=state.get(kind, {}).get("status") not in ("queued", "rendering"))
    resp = jsonify({"media": await asyncio.to_thread(_media_state, year, subject, read)})
    resp.headers["Cache-Control"] = "private, no-store"
    return resp


# --------------------------------------------------------------------------- #
# The clan's designer: pages, words, swaps and soundtrack
# --------------------------------------------------------------------------- #

def _assert_admin(user_id: int, group_id: int) -> None:
    with db_session() as s:
        user = load_user(s, user_id)
        assert_group_admin(s, user_id, group_id, manageable_guild_ids(user_id), user=user)


async def _designer_gate(year: int, group_id: int) -> int:
    """Signed in, admin of the clan, and the designer is open for the year
    (staff before then; see wrapped_designer_open)."""
    user_id = current_user_id()
    if not _valid_year(year):
        abort_problem(404, "No Wrapped for that clan")
    if not await asyncio.to_thread(wrapped_designer_open, year) \
            and not await asyncio.to_thread(_can_view, year):
        abort_problem(404, "No Wrapped for that clan")
    await asyncio.to_thread(_assert_admin, user_id, group_id)
    return user_id


def _designer_state(group_id: int, year: int) -> dict | None:
    from services import wrapped_design, wrapped_music

    payload = _read_group(group_id, year)
    if payload is None:
        payload = _generate_group(group_id, year)
    if payload is None:
        return None
    with db_session() as s:
        design = wrapped_design.load(s, group_id, year)
    return {
        "story": _public(payload),
        "design": design,
        "default_order": wrapped_design.page_ids(payload.get("slides") or []),
        "available": wrapped_design.page_ids(payload.get("available") or payload.get("slides") or []),
        "tracks": wrapped_music.catalogue(),
        "default_track": wrapped_music.DEFAULT_TRACK,
        "media": _media_state(year, f"g{group_id}", lambda: payload),
    }


@wrapped_bp.get("/wrapped/<int:year>/groups/<int:group_id>/design")
async def get_group_wrapped_design(year: int, group_id: int):
    await _designer_gate(year, group_id)
    state = await asyncio.to_thread(_designer_state, group_id, year)
    if state is None:
        return abort_problem(404, "This clan has no Wrapped for that year")
    resp = jsonify(state)
    resp.headers["Cache-Control"] = "private, no-store"
    return resp


def _save_design(user_id: int, group_id: int, year: int, design: dict) -> dict:
    from db import AuditLog
    from services import wrapped_design

    payload = _read_group(group_id, year)
    if payload is None:
        abort_problem(409, "This clan has no Wrapped for that year")
    available = wrapped_design.page_ids(payload.get("available") or payload.get("slides") or [])
    with db_session() as s:
        before = wrapped_design.load(s, group_id, year)
        saved = wrapped_design.save(s, group_id, year, design, user_id, available)
        s.add(AuditLog(
            actor_user_id=user_id, group_id=group_id, action="wrapped_design.update",
            target=f"wrapped_design.{year}",
            before=json.dumps(before, separators=(",", ":")) if before else None,
            after=json.dumps(saved, separators=(",", ":")),
        ))
        s.commit()
    return saved


@wrapped_bp.put("/wrapped/<int:year>/groups/<int:group_id>/design")
async def put_group_wrapped_design(year: int, group_id: int):
    """Save the design. ``render: true`` also queues a fresh video (and GIF)
    at the front of the line, since the old one no longer matches."""
    from services import wrapped_media as wm

    user_id = await _designer_gate(year, group_id)
    body = await json_body()
    design = body.get("design")
    if not isinstance(design, dict):
        return abort_problem(422, "design must be an object")
    saved = await asyncio.to_thread(_save_design, user_id, group_id, year, design)
    subject = f"g{group_id}"
    if body.get("render"):
        conn = _redis()
        if conn is None:
            return abort_problem(503, "Saved, but the video could not be queued. Try again shortly")
        day_key = f"wrapped:media:greq:{group_id}:{date.today().isoformat()}"
        used = conn.incr(day_key)
        if used == 1:
            conn.expire(day_key, 2 * 86400)
        if used > _GROUP_RENDERS_PER_DAY and not await asyncio.to_thread(_viewer_staff, user_id):
            return abort_problem(429, "Saved. That's plenty of videos for today, try again tomorrow")
        for kind in wm.KINDS:
            await asyncio.to_thread(wm.enqueue, conn, year, subject, kind, priority="hi",
                                    requested_by=user_id, force=True)
        await asyncio.to_thread(_unlink_media, group_id, year)
    state = await asyncio.to_thread(_media_state, year, subject, lambda: _read_group(group_id, year))
    resp = jsonify({"design": saved, "media": state})
    resp.headers["Cache-Control"] = "private, no-store"
    return resp


# A clan's saved-and-rendered designs per day. Each is a real render.
_GROUP_RENDERS_PER_DAY = 6


def _unlink_media(group_id: int, year: int) -> None:
    """The stored files were made for the old design: stop linking them so
    the page offers the new ones as they finish."""
    from services.wrapped_group import load_group_wrapped, save_group_wrapped

    with db_session() as s:
        payload = load_group_wrapped(s, group_id, year)
        if payload and payload.get("media"):
            payload.pop("media", None)
            save_group_wrapped(s, group_id, year, payload)
            s.commit()


@wrapped_bp.get("/wrapped/<int:year>/open")
async def get_wrapped_open(year: int):
    """Whether this viewer may see the year's stories (and a clan admin its
    designer): true for everyone once launched, before that for staff only.
    The website uses it to show or hide the Wrapped tab."""
    if not _valid_year(year):
        return jsonify({"open": False, "public": False, "designer": False})
    public = await asyncio.to_thread(wrapped_public, year)
    can = public or await asyncio.to_thread(_can_view, year)
    designer = can or await asyncio.to_thread(wrapped_designer_open, year)
    resp = jsonify({"open": bool(can), "public": bool(public), "designer": bool(designer)})
    resp.headers["Cache-Control"] = "private, no-store"
    return resp
