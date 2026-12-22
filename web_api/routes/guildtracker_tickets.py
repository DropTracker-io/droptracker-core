"""Clan admin "Applications" tab: a server's GuildTracker tickets and
applications, set up from DropTracker (dev-tracker #47 t517).

Everything about who may use it and how GuildTracker is called is the same as
the "Discord server" tab; read routes/guildtracker_settings.py first. The
panels live in GuildTracker and are checked there; we pass them through and
log who changed what.

Questions about an applicant's account carry a stat key, which
services/application_stats.py lists here and answers when somebody applies
(api/routes/guildtracker_lookup.py).

Wording rule (private integration): nothing returned for display says API,
app, key, webhook or developer.
"""
from __future__ import annotations

import asyncio

from quart import Blueprint, jsonify, request

from web_api.common import abort_problem, db_session, private_no_store
from web_api.deps import current_user_id, is_superadmin, json_body
from web_api.routes.guildtracker import CONNECT_URL, _audit, _gate
from web_api.routes.guildtracker_settings import _MESSAGES, _state_of, _target

guildtracker_tickets_bp = Blueprint("v1_guildtracker_tickets", __name__)

FLAG = "guildtracker_tickets"
MODULE_URL = "https://guildtracker.app/dashboard/{guild_id}/m/tickets"
#: GuildTracker's own refusals whose text is written for the person editing.
_SHOWN = {"invalid_settings": 422, "gone": 409}


def _enabled(s, group_id: int, user) -> bool:
    from services import feature_flags

    return feature_flags.is_enabled(FLAG, user_id=user.user_id if user else None, group_ids=[group_id],
                                    is_staff=is_superadmin(user), session=s)


@guildtracker_tickets_bp.get("/groups/<int:group_id>/applications/available")
async def applications_available(group_id: int):
    """Whether to show the tab. Cheap: never calls GuildTracker."""
    user_id = current_user_id()

    def _load():
        with db_session() as s:
            _, user = _gate(s, user_id, group_id)
            return {"available": _enabled(s, group_id, user)}

    return private_no_store(jsonify(await asyncio.to_thread(_load)))


@guildtracker_tickets_bp.get("/groups/<int:group_id>/applications")
async def get_applications(group_id: int):
    user_id = current_user_id()

    def _load():
        with db_session() as s:
            group, user = _gate(s, user_id, group_id)
            if not _enabled(s, group_id, user):
                return {"available": False}
            target = _target(s, group, user)
        out = {"available": True, "state": "ready", "enabled": False, "panels": [], "channels": [], "roles": [],
               "account_questions": False,
               "dashboard_url": MODULE_URL.format(guild_id=target.guild_id) if target.guild_id else None,
               "connect_url": CONNECT_URL.format(guild_id=target.guild_id) if target.guild_id else None}
        if not target.guild_id:
            return {**out, "state": "no_server"}
        if not target.connected:
            return {**out, "state": "not_connected"}
        if not target.discord_id:
            return {**out, "state": "not_manager"}
        from utils import guildtracker as gt

        try:
            body = gt.interactive_client().ticket_panels(target.guild_id, target.discord_id)
        except gt.GuildTrackerError as exc:
            return {**out, "state": _state_of(exc)}
        return {**out, "enabled": body.get("enabled") is True, "account_questions": bool(body.get("account_service")),
                **{k: body.get(k) or [] for k in ("panels", "channels", "roles")}}

    return private_no_store(jsonify(await asyncio.to_thread(_load)))


@guildtracker_tickets_bp.get("/groups/<int:group_id>/applications/stats")
async def search_stats(group_id: int):
    """What a question about the applicant's account can ask for (``?q=``)."""
    user_id = current_user_id()
    query = (request.args.get("q") or "")[:60]

    def _load():
        from services import application_stats

        with db_session() as s:
            _, user = _gate(s, user_id, group_id)
            if not _enabled(s, group_id, user):
                abort_problem(404, "Not available", "This isn't available for your clan yet.")
            return {"stats": application_stats.search(s, query)}

    return private_no_store(jsonify(await asyncio.to_thread(_load)))


async def _change(group_id: int, call, message: str, details: dict):
    """Run one change on GuildTracker as the signed-in user, then log it."""
    user_id = current_user_id()

    def _apply():
        with db_session() as s:
            group, user = _gate(s, user_id, group_id)
            if not _enabled(s, group_id, user):
                abort_problem(404, "Not available", "This isn't available for your clan yet.")
            target = _target(s, group, user)
        state = ("no_server" if not target.guild_id else "not_connected" if not target.connected
                 else "not_manager" if not target.discord_id else None)
        if state:
            abort_problem(403 if state == "not_manager" else 409, "Can't change this", _MESSAGES[state], extra={"code": state})
        from utils import guildtracker as gt

        try:
            result = call(gt.interactive_client(), target.guild_id, target.discord_id)
        except gt.GuildTrackerError as exc:
            if exc.code in _SHOWN:
                abort_problem(_SHOWN[exc.code], "Can't save this", exc.message, extra={"code": exc.code})
            state = _state_of(exc)
            detail = _MESSAGES[state]
            if state == "unavailable" and exc.status == 0:
                # No answer to a change that was sent: it may have gone through.
                detail = "GuildTracker didn't answer. Reload to see whether your change was saved."
            abort_problem({"not_manager": 403, "not_allowed": 403, "cannot_verify": 503, "unavailable": 503}.get(state, 409),
                          "Can't change this", detail, extra={"code": state})
        with db_session() as s:
            group, user = _gate(s, user_id, group_id)
            _audit(s, user, group, message, {"action": "guildtracker_tickets", "guild_id": target.guild_id, **details})
            s.commit()
        return result

    return private_no_store(jsonify(await asyncio.to_thread(_apply)))


async def _panel_body() -> dict:
    body = await json_body()
    panel = body.get("panel")
    if not isinstance(panel, dict):
        abort_problem(400, "Invalid panel", "That couldn't be read.")
    return panel


@guildtracker_tickets_bp.post("/groups/<int:group_id>/applications/panels")
async def create_panel(group_id: int):
    panel = await _panel_body()
    title = str(panel.get("title") or "")[:80]
    return await _change(group_id, lambda c, g, who: c.save_ticket_panel(g, who, panel),
                         f"Ticket panel created: {title}", {"change": "create"})


@guildtracker_tickets_bp.put("/groups/<int:group_id>/applications/panels/<int:panel_id>")
async def save_panel(group_id: int, panel_id: int):
    panel = await _panel_body()
    title = str(panel.get("title") or "")[:80]
    return await _change(group_id, lambda c, g, who: c.save_ticket_panel(g, who, panel, panel_id),
                         f"Ticket panel changed: {title}", {"change": "update", "panel_id": panel_id})


@guildtracker_tickets_bp.delete("/groups/<int:group_id>/applications/panels/<int:panel_id>")
async def delete_panel(group_id: int, panel_id: int):
    return await _change(group_id, lambda c, g, who: c.ticket_panel_action(g, who, panel_id, "delete"),
                         "Ticket panel deleted", {"change": "delete", "panel_id": panel_id})


@guildtracker_tickets_bp.post("/groups/<int:group_id>/applications/panels/<int:panel_id>/publish")
async def publish_panel(group_id: int, panel_id: int):
    """Post the panel's message on Discord, or update the one that's there."""
    return await _change(group_id, lambda c, g, who: c.ticket_panel_action(g, who, panel_id, "publish"),
                         "Ticket panel posted", {"change": "publish", "panel_id": panel_id})


@guildtracker_tickets_bp.put("/groups/<int:group_id>/applications/enabled")
async def set_enabled(group_id: int):
    enabled = (await json_body()).get("enabled")
    if not isinstance(enabled, bool):
        abort_problem(400, "Invalid settings", "That couldn't be read.")
    return await _change(group_id, lambda c, g, who: c.set_tickets_enabled(g, who, enabled),
                         f"Tickets turned {'on' if enabled else 'off'}", {"change": "enabled", "enabled": enabled})
