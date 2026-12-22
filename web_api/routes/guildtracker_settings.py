"""Clan admin "Discord server" tab: a server's GuildTracker settings, shown
and partly changed from DropTracker (dev-tracker #47).

Who may use it, all of these at once:

* the ``guildtracker_settings`` flag is on for them (staff only at first);
* ``settings.edit`` in the clan;
* Manage Server on the clan's Discord server **right now**. GuildTracker asks
  Discord on every call, for the signed-in user's own Discord id, which is
  taken from the session and never from the request. Our login copy of a
  user's servers can be days old, so it is not used here;
* someone allowed it for that server in GuildTracker, separately from
  connecting.

Unlike the card (routes/guildtracker.py) these calls go to GuildTracker while
the person waits, so they run in a thread, once, with no database session
held open. GuildTracker validates every value, decides which features may be
changed from here, and keeps the audit trail; we log who did it too.

Wording rule (private integration): nothing returned for display says API,
app, key, webhook or developer.
"""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import Optional

from quart import Blueprint, jsonify

from web_api.common import abort_problem, db_session, private_no_store
from web_api.deps import current_user_id, is_superadmin, json_body
from web_api.routes.guildtracker import CONNECT_URL, _audit, _gate

guildtracker_settings_bp = Blueprint("v1_guildtracker_settings", __name__)

FLAG = "guildtracker_settings"
DASHBOARD_URL = "https://guildtracker.app/dashboard/{guild_id}"
_MODULE_RE = re.compile(r"^[a-z_]{1,32}$")


@dataclass
class _Target:
    guild_id: Optional[str]
    connected: bool
    discord_id: Optional[str]


def _enabled(s, group_id: int, user) -> bool:
    from services import feature_flags

    return feature_flags.is_enabled(FLAG, user_id=user.user_id if user else None, group_ids=[group_id],
                                    is_staff=is_superadmin(user), session=s)


def _target(s, group, user) -> _Target:
    from db.models.guildtracker import GuildTrackerLink

    guild_id = (str(group.guild_id).strip() if group.guild_id else "") or None
    link = s.get(GuildTrackerLink, int(group.group_id))
    connected = bool(link is not None and link.connected and guild_id and str(link.guild_id) == guild_id)
    discord_id = str(user.discord_id).strip() if user is not None and user.discord_id else None
    return _Target(guild_id, connected, discord_id)


def _state_of(exc) -> str:
    """Why GuildTracker said no, as a state the page explains."""
    from utils.guildtracker import MissingScope

    if isinstance(exc, MissingScope):
        return "not_allowed"
    return {"not_connected": "not_connected", "bot_missing": "bot_missing", "not_manager": "not_manager",
            "cannot_verify": "cannot_verify"}.get(exc.code or "", "unavailable")


_MESSAGES = {
    "no_server": "Set your clan's Discord server first.",
    "not_connected": "Connect GuildTracker on your Discord server first.",
    "bot_missing": "GuildTracker is no longer in your Discord server.",
    "not_allowed": "Changing settings from here is switched off in GuildTracker.",
    "not_manager": "You need the Manage Server permission on Discord to change this.",
    "cannot_verify": "Discord couldn't confirm your permissions. Try again in a moment.",
    "unavailable": "GuildTracker couldn't be reached. Nothing was changed.",
}


@guildtracker_settings_bp.get("/groups/<int:group_id>/discord-server/available")
async def discord_server_available(group_id: int):
    """Whether to show the tab. Cheap: never calls GuildTracker."""
    user_id = current_user_id()

    def _load():
        with db_session() as s:
            _, user = _gate(s, user_id, group_id)
            return {"available": _enabled(s, group_id, user)}

    return private_no_store(jsonify(await asyncio.to_thread(_load)))


@guildtracker_settings_bp.get("/groups/<int:group_id>/discord-server")
async def get_discord_server(group_id: int):
    user_id = current_user_id()

    def _load():
        with db_session() as s:
            group, user = _gate(s, user_id, group_id)
            if not _enabled(s, group_id, user):
                return {"available": False}
            target = _target(s, group, user)
        out = {"available": True, "state": "ready", "modules": [], "channels": [], "roles": [],
               "dashboard_url": DASHBOARD_URL.format(guild_id=target.guild_id) if target.guild_id else None,
               "connect_url": CONNECT_URL.format(guild_id=target.guild_id) if target.guild_id else None}
        if not target.guild_id:
            return {**out, "state": "no_server"}
        if not target.connected:
            return {**out, "state": "not_connected"}
        if not target.discord_id:
            return {**out, "state": "not_manager"}
        from utils import guildtracker as gt

        try:
            body = gt.interactive_client().server_settings(target.guild_id, target.discord_id)
        except gt.GuildTrackerError as exc:
            return {**out, "state": _state_of(exc)}
        return {**out, **{k: body.get(k) or [] for k in ("modules", "channels", "roles")}}

    return private_no_store(jsonify(await asyncio.to_thread(_load)))


@guildtracker_settings_bp.patch("/groups/<int:group_id>/discord-server/<module>")
async def save_discord_server(group_id: int, module: str):
    """``{"enabled"?, "data"?, "version"?}``: switch a feature on or off, or
    save the settings that changed."""
    user_id = current_user_id()
    body = await json_body()
    data, enabled, version = body.get("data"), body.get("enabled"), body.get("version")
    if (not _MODULE_RE.match(module) or (data is not None and not isinstance(data, dict))
            or (enabled is not None and not isinstance(enabled, bool))
            or (version is not None and (isinstance(version, bool) or not isinstance(version, int)))
            or (data is None and enabled is None)):
        abort_problem(400, "Invalid settings", "Those settings couldn't be read.")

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
            saved = gt.interactive_client().save_server_settings(
                target.guild_id, module, target.discord_id, data=data, enabled=enabled, version=version)
        except gt.GuildTrackerError as exc:
            if exc.code in ("invalid_settings", "stale", "not_editable"):
                abort_problem({"invalid_settings": 422, "stale": 409}.get(exc.code, 403), "Can't save this",
                              exc.message, extra={"code": exc.code})
            state = _state_of(exc)
            detail = _MESSAGES[state]
            if state == "unavailable" and exc.status == 0:
                # No answer to a save that was sent: it may have gone through.
                detail = "GuildTracker didn't answer. Reload to see whether your change was saved."
            abort_problem({"not_manager": 403, "not_allowed": 403, "cannot_verify": 503, "unavailable": 503}.get(state, 409),
                          "Can't change this", detail, extra={"code": state})
        with db_session() as s:
            group, user = _gate(s, user_id, group_id)
            _audit(s, user, group, f"GuildTracker settings changed: {module}",
                   {"action": "guildtracker_settings", "module": module, "enabled": enabled,
                    "changed": sorted(str(k) for k in data)[:50] if data else [], "guild_id": target.guild_id})
            s.commit()
        return saved

    return private_no_store(jsonify(await asyncio.to_thread(_apply)))
