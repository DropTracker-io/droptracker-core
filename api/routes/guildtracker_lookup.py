"""``POST /guildtracker/lookup``: GuildTracker asks what we know about the
account behind a clan application (dev-tracker #47 t517).

One signed JSON request, one answer, while the applicant waits in Discord::

    {"op": "stats",    "guild_id", "query"}
    {"op": "accounts", "guild_id", "user_id"}
    {"op": "values",   "guild_id", "user_id", "account_id" | "name", "stats": [...], "refresh": bool}

**Authentication.** ``X-GuildTracker-Signature: t=<unix>,v1=<hmac>`` over
``"<t>." + body``. The secret is the SHA-256 of our GuildTracker key: they
only store that digest, we can derive it, and nobody else has either. Without
a key configured, or with a bad signature, the route answers 404 like any
unknown path. Only servers that connected The DropTracker get answers.

What is known and how sure we have to be lives in
``services/application_stats.py``. A hidden account is only ever shown to the
Discord user who claimed it (and so to the staff they apply to).
"""
import asyncio
import hashlib
import hmac
import json
import os
import time
from datetime import timedelta

from quart import Blueprint, jsonify, request
from quart_rate_limiter import rate_limit

guildtracker_lookup_bp = Blueprint("guildtracker_lookup", __name__)

_MAX_BODY_BYTES = 32 * 1024
_MAX_AGE_SECONDS = 300


def verify(body: bytes, header: str, key: str, now=None) -> bool:
    parts = dict(p.split("=", 1) for p in (header or "").split(",") if "=" in p)
    stamp, given = parts.get("t", ""), parts.get("v1", "")
    if not key or not stamp.isdigit() or abs((time.time() if now is None else now) - int(stamp)) > _MAX_AGE_SECONDS:
        return False
    secret = hashlib.sha256(key.encode()).hexdigest()
    want = hmac.new(secret.encode(), f"{stamp}.".encode() + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(want.encode(), given.encode())


def _connected(s, guild_id: str) -> bool:
    from db.models.guildtracker import GuildTrackerLink

    return s.query(GuildTrackerLink.group_id).filter(
        GuildTrackerLink.guild_id == guild_id, GuildTrackerLink.connected.is_(True)).first() is not None


def _with_session(fn, *args):
    from api.core import get_db_session

    s = get_db_session()
    try:
        return fn(s, *args)
    finally:
        s.close()


def _id(value):
    text = str(value if value is not None else "").strip()
    return text if text.isdigit() and len(text) <= 20 else None


@guildtracker_lookup_bp.post("/guildtracker/lookup")
@rate_limit(limit=600, period=timedelta(seconds=60))
async def lookup():
    raw = await request.get_data()
    key = os.getenv("GUILDTRACKER_API_KEY", "").strip()
    if len(raw) > _MAX_BODY_BYTES or not verify(raw, request.headers.get("X-GuildTracker-Signature", ""), key):
        return jsonify({"error": "Resource not found"}), 404
    try:
        data = json.loads(raw)
    except ValueError:
        data = None
    guild_id = _id(data.get("guild_id")) if isinstance(data, dict) else None
    if guild_id is None:
        return jsonify({"error": "bad request"}), 400
    if not await asyncio.to_thread(_with_session, _connected, guild_id):
        return jsonify({"error": "not connected"}), 403

    from services import application_stats as stats

    op = data.get("op")
    if op == "stats":
        found = await asyncio.to_thread(_with_session, stats.search, str(data.get("query") or "")[:60])
        return jsonify({"stats": found})
    user_id = _id(data.get("user_id"))
    if user_id is None:
        return jsonify({"error": "bad request"}), 400
    if op == "accounts":
        return jsonify({"accounts": await asyncio.to_thread(_with_session, stats.accounts_of, user_id)})
    if op == "values":
        return await _values(stats, data, user_id)
    return jsonify({"error": "bad request"}), 400


async def _values(stats, data: dict, user_id: str):
    account_id, name = _id(data.get("account_id")), " ".join(str(data.get("name") or "").split())
    if account_id is None and not 1 <= len(name) <= 12:
        # Longer than any in-game name: don't send it to the hiscores.
        return jsonify({"account": None, "values": {}, "steps": []})
    keys = stats.clean_keys(data.get("stats"))

    def _find(s):
        from db.models import PlayerState
        from utils.account_types import account_type_from_varbit

        player, link = stats.find_account(s, user_id, account_id=account_id, name=name)
        if player is None:
            return None
        state = s.get(PlayerState, player.player_id)
        return {"id": int(player.player_id), "name": player.player_name, "link": link, "hidden": bool(player.hidden),
                "type": account_type_from_varbit(state.account_type) if state is not None else None}

    from api.core import redis_client

    redis_conn = redis_client.client
    found = await asyncio.to_thread(_with_session, _find)
    if found is None:
        values = None if account_id is not None else await stats.untracked(name, keys, redis_conn)
        account = None if values is None else {"id": None, "name": name, "link": "none", "url": None}
        return jsonify({"account": account, "values": values or {}, "steps": stats.how_to(False)})
    if stats.needs_hiscores(keys):
        await stats.refresh(found["id"], found["name"], found["type"], now=data.get("refresh") is True, redis_conn=redis_conn)

    def _read(s):
        from db.models import Player

        return stats.values_for(s, s.get(Player, found["id"]), keys)

    from utils.site_urls import player_url

    return jsonify({
        "account": {"id": str(found["id"]), "name": found["name"], "link": found["link"],
                    "url": None if found["hidden"] else player_url(found["id"])},
        "values": await asyncio.to_thread(_with_session, _read), "steps": stats.how_to(True)})
