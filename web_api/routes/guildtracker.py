"""Clan settings: the GuildTracker card (dev-tracker #47 t508).

Group admins (``settings.edit``) see whether their Discord server has
connected GuildTracker, what is on (nicknames, voice time), the problems the
worker recorded, and on a shared server which clan sets nicknames (D3).

Visible only while the ``guildtracker_link`` flag is on for the clan (or the
viewer is staff and the flag is staff-on): otherwise ``available`` is false
and the website shows nothing. Never opens a Discord connection and never
calls GuildTracker: everything here reads what the worker in
``droptracker-player-updates`` stored, and writes requests it acts on.

Voice time rules are ordinary group config keys (category ``guildtracker``),
saved through ``PATCH /groups/{id}/config``.

Wording rule (private integration): nothing returned for display says API,
app, key, webhook or developer.
"""
from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime

from quart import Blueprint, jsonify
from sqlalchemy import bindparam, text

from web_api.common import abort_problem, db_session, private_no_store
from web_api.deps import (assert_group_permission, current_user_id, is_superadmin, json_body, load_user,
                          manageable_guild_ids)

guildtracker_bp = Blueprint("v1_guildtracker", __name__)

CONNECT_URL = "https://guildtracker.app/dashboard/{guild_id}/integrations"
NAMES_URL = "https://guildtracker.app/dashboard/{guild_id}/m/ign"
ISSUE_LIMIT = 50
_ISSUE_KINDS = ("nickname_failed", "name_taken", "member_owned", "blocked_name", "unclaimed_name")


def _iso(dt):
    return dt.isoformat() + "Z" if isinstance(dt, datetime) else None


def _gate(s, user_id: int, group_id: int):
    from db.models import Group

    group = s.get(Group, int(group_id))
    if group is None:
        abort_problem(404, "Group not found", f"No group {group_id}.")
    user = load_user(s, user_id)
    assert_group_permission(s, user_id, group_id, "settings.edit", manageable_guild_ids(user_id), user=user)
    return group, user


def _available(s, group_id: int, user) -> bool:
    from services.guildtracker_link import link_enabled

    return link_enabled(group_id, user_id=user.user_id if user else None,
                        is_staff=is_superadmin(user), session=s)


def _member_names(s, group_id: int, discord_ids) -> dict:
    """discord id -> the member's account name to show (their main in this
    clan, else any visible claimed account). Hidden accounts are never named."""
    ids = sorted({str(d) for d in discord_ids})
    if not ids:
        return {}
    stmt = text(
        "SELECT u.discord_id, p.player_name, (m.player_id = p.player_id) AS is_main "
        "FROM users u JOIN players p ON p.user_id = u.user_id "
        "LEFT JOIN user_group_mains m ON m.user_id = u.user_id AND m.group_id = :gid "
        "WHERE u.discord_id IN :ids AND COALESCE(p.hidden, 0) = 0 AND COALESCE(u.hidden, 0) = 0"
    ).bindparams(bindparam("ids", expanding=True))
    out: dict = {}
    for did, name, is_main in s.execute(stmt, {"gid": int(group_id), "ids": ids}).fetchall():
        if did not in out or is_main:
            out[str(did)] = name
    return out


def _card(s, group, user) -> dict:
    from db.models.guildtracker import GuildTrackerLink, GuildTrackerNameIssue
    from services import voice_points
    from services.guildtracker_link import SCOPE_NAMES_WRITE, SCOPE_VOICE, has_scope

    gid = int(group.group_id)
    guild_id = (str(group.guild_id).strip() if group.guild_id else "") or None
    out = {
        "available": True,
        "group_id": gid,
        "guild_id": guild_id,
        "connect_url": CONNECT_URL.format(guild_id=guild_id) if guild_id else None,
        "connected": False,
    }
    link = s.get(GuildTrackerLink, gid)
    if link is None or not link.connected or (guild_id and link.guild_id != guild_id):
        # An admin is probably connecting it right now: look at once.
        from services.guildtracker_link import request_link_check

        if guild_id:
            request_link_check()
    if link is None or (guild_id and link.guild_id != guild_id):
        return out
    names_allowed = has_scope(link.scopes, SCOPE_NAMES_WRITE)
    voice_allowed = has_scope(link.scopes, SCOPE_VOICE)
    out.update({
        "connected": bool(link.connected),
        "connected_at": _iso(link.connected_at),
        "disconnected_at": _iso(link.disconnected_at),
        "bot_present": bool(link.bot_present),
        "last_seen_at": _iso(link.last_seen_at),
        "names": {
            "allowed": names_allowed,
            "settings_url": NAMES_URL.format(guild_id=link.guild_id),
            "this_clan": bool(link.names_source),
            "switched_off": link.names_off_at is not None,
            "last_full_sync_at": _iso(link.last_full_sync_at),
            "resync_pending": link.resync_requested_at is not None,
        },
        "voice": {"allowed": voice_allowed},
    })
    # Other clans on the same server (D3).
    shared = s.execute(text(
        "SELECT l.group_id, g.group_name, l.names_source FROM guildtracker_links l "
        "JOIN `groups` g ON g.group_id = l.group_id "
        "WHERE l.guild_id = :guild AND l.group_id <> :gid ORDER BY l.group_id"),
        {"guild": link.guild_id, "gid": gid}).fetchall()
    out["shared_with"] = [{"group_id": int(r[0]), "group_name": r[1], "names_clan": bool(r[2])} for r in shared]

    rows = (s.query(GuildTrackerNameIssue).filter(GuildTrackerNameIssue.group_id == gid)
            .order_by(GuildTrackerNameIssue.updated_at.desc()).limit(ISSUE_LIMIT * len(_ISSUE_KINDS)).all())
    names = _member_names(s, gid, [r.discord_user_id for r in rows])
    issues = {k: [] for k in _ISSUE_KINDS}
    for r in rows:
        bucket = issues.get(r.kind)
        if bucket is None or len(bucket) >= ISSUE_LIMIT:
            continue
        bucket.append({"discord_id": r.discord_user_id, "name": names.get(r.discord_user_id),
                       "detail": r.detail, "at": _iso(r.updated_at)})
    out["issues"] = issues

    from db.point_standings import group_points_active

    out["voice"]["points_active"] = bool(group_points_active(gid, session=s))
    rules = voice_points.load_rules(s, gid)
    out["voice"]["awarding"] = bool(link.connected and voice_allowed and rules.active and out["voice"]["points_active"])
    return out


@guildtracker_bp.get("/groups/<int:group_id>/guildtracker")
async def get_guildtracker_card(group_id: int):
    user_id = current_user_id()

    def _load():
        with db_session() as s:
            group, user = _gate(s, user_id, group_id)
            if not _available(s, group_id, user):
                return {"available": False}
            return _card(s, group, user)

    return private_no_store(jsonify(await asyncio.to_thread(_load)))


def _audit(s, user, group, message: str, details: dict) -> None:
    from db.models.analytics import Log

    payload = {**details, "actor_user_id": user.user_id if user else None,
               "group_id": group.group_id, "group_name": group.group_name}
    s.add(Log(level="INFO", source="group_guildtracker", message=message,
              details=json.dumps(payload), timestamp=int(time.time())))


@guildtracker_bp.post("/groups/<int:group_id>/guildtracker/names-clan")
async def set_names_clan_route(group_id: int):
    """Make this clan the one whose accounts set Discord nicknames on its
    server (D3). The other clan on the server loses it."""
    user_id = current_user_id()

    def _apply():
        from db.models import Group
        from services.guildtracker_events import set_state
        from services.guildtracker_link import get_link, set_names_clan
        from services.guildtracker_worker import NAMES_MOVED_PREFIX

        with db_session() as s:
            group, user = _gate(s, user_id, group_id)
            if not _available(s, group_id, user):
                abort_problem(404, "Not available", "This setting isn't available for your clan yet.")
            link = get_link(s, group_id)
            if link is None or not link.connected:
                abort_problem(409, "Not connected", "Connect GuildTracker on your Discord server first.")
            previous = set_names_clan(s, group_id)
            if previous is not None:
                set_state(s, f"{NAMES_MOVED_PREFIX}{group_id}", str(previous))
            prev_name = s.get(Group, previous).group_name if previous is not None else None
            _audit(s, user, group, f"Discord nicknames now set from {group.group_name}",
                   {"action": "guildtracker_names_clan", "previous_group_id": previous})
            s.commit()
            return {"ok": True, "previous_group_id": previous, "previous_group_name": prev_name,
                    "card": _card(s, group, user)}

    return private_no_store(jsonify(await asyncio.to_thread(_apply)))


@guildtracker_bp.post("/groups/<int:group_id>/guildtracker/resync")
async def resync_route(group_id: int):
    """Queue a full nickname sync (rate-limited: once per 10 minutes)."""
    user_id = current_user_id()

    def _apply():
        from services.guildtracker_link import get_link
        from services.guildtracker_names import request_resync

        with db_session() as s:
            group, user = _gate(s, user_id, group_id)
            if not _available(s, group_id, user):
                abort_problem(404, "Not available", "This setting isn't available for your clan yet.")
            link = get_link(s, group_id)
            if link is None or not link.connected or not link.names_source:
                abort_problem(409, "Not set", "This clan doesn't set Discord nicknames on its server.")
            if not request_resync(s, group_id):
                abort_problem(429, "Try again later", "Nicknames were synced in the last 10 minutes.")
            _audit(s, user, group, "Nickname re-sync requested", {"action": "guildtracker_resync"})
            s.commit()
            return {"ok": True, "card": _card(s, group, user)}

    return private_no_store(jsonify(await asyncio.to_thread(_apply)))


@guildtracker_bp.get("/groups/<int:group_id>/voice-time/me")
async def my_voice_time(group_id: int):
    """The signed-in member's counted voice time this month in this clan
    (t509), from the stored carry rows. ``{"enabled": false}`` when the clan
    does not award voice time."""
    user_id = current_user_id()

    def _load():
        from services import voice_points
        from services.guildtracker_link import SCOPE_VOICE, get_link, has_scope, link_enabled

        with db_session() as s:
            user = load_user(s, user_id)
            if user is None or not user.discord_id:
                return {"enabled": False}
            link = get_link(s, group_id)
            if (link is None or not link.connected or not has_scope(link.scopes, SCOPE_VOICE)
                    or not link_enabled(group_id, session=s)):
                return {"enabled": False}
            if not voice_points.load_rules(s, group_id).active:
                return {"enabled": False}
            summary = voice_points.month_summary(s, group_id, str(user.discord_id))
            return {"enabled": True, **summary, "label": voice_points.format_duration(summary["seconds"])}

    return private_no_store(jsonify(await asyncio.to_thread(_load)))
