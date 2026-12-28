"""``POST /api/v1/internal/groups/members/confirm`` — add one confirmed member.

The write behind the data API's ``POST /v2/groups/{id}/members/confirm``
(ticket #620). A clan site that adds a player to the clan's WiseOldMan group
itself used to wait for our next roster sync (up to 12 hours) before its group
key could read that player. This checks that ONE player against WiseOldMan
(one small request, not the roster) and, if WOM lists them in the clan's
group, writes the same membership the sync would have written.

The data API's DB user is SELECT-only, so it authorizes the key (a group key,
its own group), resolves the player and forwards here with the shared internal
key. This route trusts that decision and re-checks what the write needs.
WiseOldMan stays the only authority on who is in a clan: nothing here adds a
player WOM does not list, and ``Player.add_group`` still honours a player's
opt-out (ticket #571).

Body: ``{group_id, player_id, api_key_id}``. Always answers 200 with a
``status`` the data API maps to its own response:

    added             membership written now
    already_member    nothing to do
    not_in_wom_group  WOM does not list the player in this clan's group
    opted_out         the player chose to leave this clan on the website
    no_wom_group      the clan has no WiseOldMan group to check against
    untracked         no such player, or one WOM has not confirmed yet
    wom_unavailable   WOM did not answer; nothing changed, try again
"""
from __future__ import annotations

import asyncio

from quart import Blueprint, jsonify

from db.models import Group, GroupConfiguration, Player, user_group_association
from web_api.common import abort_problem, cache_delete, db_session, private_no_store
from web_api.deps import json_body

member_confirm_bp = Blueprint("member_confirm", __name__)


def _facts(group_id: int, player_id: int) -> dict:
    """What we know before asking WOM. Read-only."""
    with db_session() as s:
        group = s.query(Group).filter(Group.group_id == group_id).first()
        if group is None:
            abort_problem(404, "Not Found", "No group with that id.")
        player = s.query(Player).filter(Player.player_id == player_id).first()
        if player is None or not player.wom_id:
            return {"status": "untracked"}
        out = {"player_id": int(player.player_id), "player_name": player.player_name}
        member = s.query(user_group_association.c.player_id).filter(
            user_group_association.c.group_id == group_id,
            user_group_association.c.player_id == player_id).first()
        if member is not None:
            return {**out, "status": "already_member"}
        if not group.wom_id:
            return {**out, "status": "no_wom_group"}
        from db.group_opt_outs import is_opted_out

        if is_opted_out(s, player_id, group_id):
            return {**out, "status": "opted_out"}
        return {**out, "status": "check", "wom_group_id": int(group.wom_id)}


def _join(group_id: int, player_id: int, api_key_id: int) -> str:
    """Write the membership; ``added`` only when a row was actually created."""
    with db_session() as s:
        group = s.query(Group).filter(Group.group_id == group_id).first()
        player = s.query(Player).filter(Player.player_id == player_id).first()
        if group is None or player is None:
            return "untracked"
        name = player.player_name
        if not player.add_group(group):  # commits; False = member already / opted out
            return "already_member"
        _announce(s, group_id, name, api_key_id)
    cache_delete(f"group:member_pids:{group_id}")
    return "added"


def _announce(s, group_id: int, player_name: str, api_key_id: int) -> None:
    """Tell the clan's log channel, as the roster sync does for its own joins.

    The sync will find this player already a member and say nothing, so
    without this the join would never be announced. Best-effort.
    """
    try:
        cfg = s.query(GroupConfiguration).filter(
            GroupConfiguration.group_id == group_id,
            GroupConfiguration.config_key == "channel_id_to_send_logs").first()
        channel_id = (cfg.config_value or "").strip() if cfg else ""
        if not channel_id or channel_id == "0":
            return
        from services.discord_outbox import enqueue

        enqueue(s, channel_id=channel_id, embed={
            "title": "Member Added",
            "description": f"{player_name} has been added to your group. Your API key "
                           f"confirmed them as a member of your WiseOldMan group.",
            "color": 0x00FF00,
        }, ref_type="api_member_confirm", ref_id=api_key_id)
    except Exception as exc:  # noqa: BLE001 — never fail a join over its notice
        try:
            s.rollback()
        except Exception:
            pass
        print(f"[member_confirm] couldn't announce {player_name} in group {group_id}: {exc}")


@member_confirm_bp.post("/internal/groups/members/confirm")
async def internal_confirm_member():
    from web_api.routes.points import _internal_key_ok

    if not _internal_key_ok():
        abort_problem(401, "Unauthorized", "Missing or wrong internal key.")
    body = await json_body()
    try:
        group_id = int(body.get("group_id"))
        player_id = int(body.get("player_id"))
        api_key_id = int(body.get("api_key_id"))
    except Exception:
        abort_problem(400, "Bad Request", "group_id, player_id and api_key_id are required.")

    facts = await asyncio.to_thread(_facts, group_id, player_id)
    if facts["status"] == "check":
        from utils.wiseoldman import player_in_wom_group

        listed = await player_in_wom_group(facts["player_name"], facts.pop("wom_group_id"))
        if listed is None:
            facts["status"] = "wom_unavailable"
        elif not listed:
            facts["status"] = "not_in_wom_group"
        else:
            facts["status"] = await asyncio.to_thread(_join, group_id, player_id, api_key_id)
    return private_no_store(jsonify(facts))
