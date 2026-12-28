"""``POST /v2/groups/{id}/members/confirm`` — read a new member without waiting.

Ticket #620. A group key reads only its clan's members, and membership comes
from the WiseOldMan roster sync (every 12 hours, 6 on a paid tier). A clan
site that adds a player to its WOM group at join time could therefore see the
player's drops on droptracker.io and still get a 404 from its own key until
the next sync. The alternative on offer was a global key, which reads every
clan on the site to close a gap in one.

Instead the key may ask about ONE player: ``{"player": "<RSN or player id>"}``.
We check that player against the clan's WiseOldMan group and, if WOM lists
them, add the membership now. Nothing here lets a key add a player WOM does
not list in its clan, so the key's scope is still "my clan, as WOM defines
it" — just without the wait.

The data API's DB user is SELECT-only: this module authorizes and resolves,
then forwards to the website API's internal route
(``web_api/routes/member_confirm.py``), which does the WOM check and write.

Answers:
    200 {status: "added" | "already_member", player_id, player_name}
    404 no tracked player by that name (it must have submitted at least once)
    409 not_in_wom_group / opted_out / no_wom_group — nothing changed
    503 WiseOldMan did not answer; nothing changed, retry
"""
from __future__ import annotations

import asyncio
import os
import time

from quart import Blueprint, g, jsonify, request

from data_api import scope, usage
from data_api.core import SessionLocal, is_statement_timeout
from data_api.limits import check_and_charge

members_bp = Blueprint("members", __name__)

#: Priced above a read: a miss costs a WiseOldMan request from a shared budget.
CONFIRM_COST = 20
#: Per-key ceiling a minute, on top of the tier's budget. A clan gains members
#: one at a time; this is not a way to re-sync a roster.
CONFIRMS_PER_MIN = int(os.getenv("DATA_API_MEMBER_CONFIRMS_PER_MIN", "10"))
#: How long a "WOM does not list them" answer is remembered per key and player,
#: so a client retrying in a loop does not spend a WOM request each time.
REFUSAL_SECONDS = 60

FORWARD_TIMEOUT_SECONDS = 30.0

_NOT_ALLOWED = {
    "error": "forbidden",
    "detail": "Only a group key can confirm a member, and only for its own group.",
}

_REFUSALS = {
    "not_in_wom_group": "WiseOldMan does not list this player in your clan's group. "
                        "Add them there first, then call this again.",
    "opted_out": "This player chose to leave your clan on droptracker.io, so they "
                 "cannot be added back from here.",
    "no_wom_group": "Your clan has no WiseOldMan group set on droptracker.io to "
                    "confirm members against.",
}


def _json(payload, status: int, headers: dict | None = None):
    response = jsonify(payload)
    response.status_code = status
    for name, value in (headers or {}).items():
        response.headers[name] = value
    return response


def _redis():
    from utils.redis import RedisClient

    return RedisClient().client


def _rate_ok(key_id: int) -> bool:
    """The per-key confirms-per-minute ceiling (fails open on Redis)."""
    try:
        conn = _redis()
        bucket = f"dataapi:memconfirm:{int(key_id)}:{int(time.time()) // 60}"
        count = conn.incr(bucket)
        if count == 1:
            conn.expire(bucket, 120)
        return int(count) <= CONFIRMS_PER_MIN
    except Exception:
        return True


def _refusal_key(key_id: int, player_id: int) -> str:
    return f"dataapi:memconfirm:no:{int(key_id)}:{int(player_id)}"


def recent_refusal(key_id: int, player_id: int) -> str | None:
    try:
        stored = _redis().get(_refusal_key(key_id, player_id))
        if isinstance(stored, bytes):
            stored = stored.decode("utf-8", "replace")
        return stored if stored in _REFUSALS else None
    except Exception:
        return None


def remember_refusal(key_id: int, player_id: int, status: str) -> None:
    try:
        _redis().set(_refusal_key(key_id, player_id), status, ex=REFUSAL_SECONDS)
    except Exception:
        pass


def _lookup(group_id: int, ref: str):
    """``(player_id, player_name, is_member)`` for a visible player, or None.

    A hidden player is "not found" here as everywhere else in this API.
    """
    from sqlalchemy import text

    session = SessionLocal()
    try:
        player_id = scope.resolve_player_ref(session, ref)
        if player_id is None or not scope.visible_player_ids(session, [player_id]):
            return None
        row = session.execute(text(
            "SELECT player_name FROM players WHERE player_id = :pid"
        ).bindparams(pid=int(player_id))).first()
        if row is None:
            return None
        member = session.execute(text(
            "SELECT 1 FROM user_group_association "
            "WHERE group_id = :gid AND player_id = :pid LIMIT 1"
        ).bindparams(gid=int(group_id), pid=int(player_id))).first()
        return int(player_id), str(row[0]), member is not None
    finally:
        session.close()


async def _forward(payload: dict):
    import httpx

    from data_api.routes.points import INTERNAL_KEY_HEADER, WEB_API_URL

    secret = (os.getenv("MANUAL_SUBMIT_KEY") or "").strip()
    async with httpx.AsyncClient(timeout=FORWARD_TIMEOUT_SECONDS) as client:
        resp = await client.post(f"{WEB_API_URL}/api/v1/internal/groups/members/confirm",
                                 json=payload, headers={INTERNAL_KEY_HEADER: secret})
    try:
        data = resp.json()
    except Exception:
        data = {}
    return resp.status_code, data


@members_bp.route("/groups/<int:group_id>/members/confirm", methods=["POST"])
async def confirm_member(group_id: int):
    key = g.api_key
    started = time.perf_counter()
    endpoint = "groups.members_confirm"

    def done(status: int, body: dict, headers: dict | None = None, cost: int = 0):
        # Metered here, so the app-wide failure hook must not meter it again.
        g.dataapi_metered = True
        usage.record(key["key_id"], endpoint, status,
                     (time.perf_counter() - started) * 1000, cost,
                     limited=status == 429)
        return _json(body, status, {"Cache-Control": "no-store", **(headers or {})})

    if (key.get("scope") != "group" or key.get("owner_type") != "group"
            or key.get("group_id") != group_id or group_id == scope.GLOBAL_GROUP_ID):
        return done(403, _NOT_ALLOWED)

    body = await request.get_json(force=True, silent=True)
    ref = body.get("player") if isinstance(body, dict) else None
    if isinstance(ref, bool) or not isinstance(ref, (str, int)) or not str(ref).strip():
        return done(400, {"error": "bad_request",
                          "detail": 'Send a JSON body like {"player": "<RSN or player id>"}.'})
    ref = str(ref).strip()
    if len(ref) > 20:
        return done(400, {"error": "bad_request",
                          "detail": "player must be an RSN or a player id."})

    decision = await asyncio.to_thread(
        check_and_charge, key["key_id"], key["limits"], CONFIRM_COST)
    if not decision.allowed:
        headers = dict(decision.headers)
        if decision.retry_after:
            headers["Retry-After"] = str(decision.retry_after)
        return done(429, {"error": "rate_limited", "limit": decision.reason,
                          "detail": f"Exceeded the {decision.reason} budget for this key."},
                    headers)
    if not await asyncio.to_thread(_rate_ok, key["key_id"]):
        return done(429, {"error": "rate_limited", "limit": "member_confirms_per_min",
                          "detail": f"At most {CONFIRMS_PER_MIN} member confirmations a "
                                    f"minute per key."},
                    {"Retry-After": str(60 - int(time.time()) % 60)})

    try:
        found = await asyncio.to_thread(_lookup, group_id, ref)
    except Exception as exc:
        if is_statement_timeout(exc):
            return done(503, {"error": "query_too_heavy", "detail": "Try again shortly."})
        raise
    if found is None:
        return done(404, {"error": "not_found",
                          "detail": "DropTracker is not tracking a player by that name or "
                                    "id yet. A player appears once their plugin has "
                                    "submitted something."}, cost=CONFIRM_COST)
    player_id, player_name, is_member = found
    who = {"group_id": group_id, "player_id": player_id, "player_name": player_name}
    if is_member:
        return done(200, {**who, "status": "already_member"}, cost=CONFIRM_COST)

    status = await asyncio.to_thread(recent_refusal, key["key_id"], player_id)
    if status is None:
        try:
            code, data = await _forward({"group_id": group_id, "player_id": player_id,
                                         "api_key_id": int(key["key_id"])})
        except Exception:
            code, data = 503, {}
        status = data.get("status") if code == 200 and isinstance(data, dict) else None
        if status in _REFUSALS:
            await asyncio.to_thread(remember_refusal, key["key_id"], player_id, status)

    if status in ("added", "already_member"):
        return done(200, {**who, "status": status}, cost=CONFIRM_COST)
    if status in _REFUSALS:
        return done(409, {**who, "error": status, "detail": _REFUSALS[status]},
                    cost=CONFIRM_COST)
    if status == "untracked":
        return done(404, {"error": "not_found",
                          "detail": "DropTracker is not tracking that player yet."},
                    cost=CONFIRM_COST)
    return done(503, {"error": "unavailable",
                      "detail": "WiseOldMan could not be reached to confirm this player. "
                                "Nothing was changed; try again shortly."},
                {"Retry-After": "30"}, cost=CONFIRM_COST)
