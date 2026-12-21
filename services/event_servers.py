"""Event servers: Discord servers run by site staff for global events.

The DropTracker Invitational is the first. It is not a DropTracker group. Staff
register it once (``event_servers`` row, edited at /admin/event-servers) with
the channels it keeps, then apply it to a staff-hosted event. Applying:

* points the event's shared Discord config at the server, with its
  announcements / standings / drop feed / staff channels;
* switches on the event-scope team Discord config there: every team (in a
  staff-hosted clan event, one per clan) gets a role and a private channel in
  the team category, and the role follows the team's roster. That part is the
  existing machinery in services/event_team_discord*.py.

Players who join the server after their team's role was handed out are picked
up by the absentee retry in event_team_discord_bot, or straight away by the
"Get my clan role" button (services/event_server_discord.py), which uses
:func:`roles_for_member` below.

Everything here is DB-only (the caller commits); no Discord calls.
"""
from __future__ import annotations

import json

# The channels a server keeps. The first four map onto the event channel kinds
# (EVENT_CHANNEL_KINDS); the rest are the server's own.
EVENT_KIND_KEYS = ("announcements", "completions", "leaderboard", "admin")
# clan_staff: private to Event Staff and every clan's "{Clan} - Staff" role,
# whose access the webhook bot keeps (services/event_server_roles.py).
CHANNEL_KEYS = EVENT_KIND_KEYS + ("team_category", "news", "welcome", "register", "clan_staff")

ROLE_BUTTON_ID = "evsrv:role"

# A team row's role is only worth handing out while its event is running or
# about to; a finished event's roles are left to retention.
LIVE_EVENT_STATUSES = ("draft", "active")


def parse_channels(raw) -> dict:
    """Stored JSON -> {key: channel id str}; bad JSON or unknown keys dropped."""
    if isinstance(raw, dict):
        data = raw
    else:
        try:
            data = json.loads(raw) if raw else {}
        except (TypeError, ValueError):
            data = {}
    if not isinstance(data, dict):
        return {}
    out = {}
    for key in CHANNEL_KEYS:
        value = data.get(key)
        if value not in (None, ""):
            value = str(value).strip()
            if value.isdigit() and 15 <= len(value) <= 21:
                out[key] = value
    return out


def clean_channels(raw: dict) -> tuple[dict, list]:
    """Validate an admin's channel map. Returns (clean, errors)."""
    if not isinstance(raw, dict):
        return {}, ["channels must be an object"]
    errors = []
    for key, value in raw.items():
        if key not in CHANNEL_KEYS:
            errors.append(f"unknown channel key '{key}'")
        elif value not in (None, ""):
            s = str(value).strip()
            if not (s.isdigit() and 15 <= len(s) <= 21):
                errors.append(f"{key} is not a Discord channel id")
    return parse_channels(raw), errors


def team_discord_config_for(server_channels: dict, team_voice: bool, current: dict) -> dict:
    """The event-scope team Discord config for this server, keeping whatever
    per-team overrides and captain settings the event already had."""
    merged = dict(current or {})
    merged.update({
        "roles_enabled": True,
        "channels_enabled": True,
        "voice_enabled": bool(team_voice),
        "forum_channel_id": None,
        "category_channel_id": server_channels.get("team_category"),
    })
    return merged


def apply_to_event(session, event, server) -> dict:
    """Point ``event``'s shared Discord config at ``server``. DB only; the
    caller runs the guild / team-row syncs and commits. Returns the channel
    kinds that were set."""
    from db import EventChannel
    from services.event_team_discord import effective_team_discord_config

    channels = parse_channels(server.channels)
    guild_changed = str(event.discord_guild_id or "") != str(server.guild_id)
    event.discord_guild_id = str(server.guild_id)

    existing = {
        row.kind: row
        for row in session.query(EventChannel).filter(EventChannel.event_id == event.id).all()
        if getattr(row, "group_id", None) is None
    }
    applied = {}
    for kind in EVENT_KIND_KEYS:
        channel_id = channels.get(kind)
        row = existing.get(kind)
        if channel_id is None:
            if row is not None and guild_changed:
                session.delete(row)  # a channel in the old server means nothing here
            continue
        applied[kind] = channel_id
        if row is None:
            session.add(EventChannel(event_id=event.id, kind=kind, channel_id=channel_id, group_id=None))
        elif str(row.channel_id) != channel_id:
            row.channel_id = channel_id
            row.message_id = None  # the standings message lives in the old channel
            row.message_updated_at = None

    current = effective_team_discord_config(getattr(event, "team_discord_config", None))
    event.team_discord_config = json.dumps(
        team_discord_config_for(channels, bool(server.team_voice), current))
    return applied


def roles_for_member(session, guild_id, discord_id) -> dict:
    """What the role button should do for one member.

    Returns ``{"linked": bool, "grants": [...], "waiting": [...]}`` where a
    grant is ``{"row_id", "role_id", "team", "event"}`` for a team whose role
    exists in this server and whose roster holds one of the member's accounts,
    and ``waiting`` lists teams whose role the bot hasn't made yet.
    """
    from db import Event, EventTeam, EventTeamDiscord, EventTeamMember, Player, User

    user = session.query(User).filter(User.discord_id == str(discord_id)).first()
    if user is None:
        return {"linked": False, "grants": [], "waiting": []}
    player_ids = [pid for (pid,) in session.query(Player.player_id)
                  .filter(Player.user_id == user.user_id).all()]
    if not player_ids:
        return {"linked": False, "grants": [], "waiting": []}

    rows = (
        session.query(EventTeamDiscord, EventTeam.name, Event.name)
        .join(EventTeam, EventTeam.id == EventTeamDiscord.team_id)
        .join(Event, Event.id == EventTeamDiscord.event_id)
        .join(EventTeamMember, EventTeamMember.team_id == EventTeamDiscord.team_id)
        .filter(EventTeamDiscord.guild_id == str(guild_id),
                EventTeamDiscord.sync_status != "delete_pending",
                Event.status.in_(LIVE_EVENT_STATUSES),
                EventTeamMember.player_id.in_(player_ids))
        .distinct()
        .order_by(EventTeamDiscord.id.asc())
        .all()
    )
    grants, waiting = [], []
    for row, team_name, event_name in rows:
        entry = {"row_id": row.id, "role_id": row.role_id, "team": team_name, "event": event_name}
        (grants if row.role_id else waiting).append(entry)
    return {"linked": True, "grants": grants, "waiting": waiting}


def reply_for(result: dict, failed: list | None = None) -> str:
    """The private reply to a role-button click. Plain and short."""
    failed = failed or []
    if not result["linked"]:
        return ("Your Discord isn't linked to a DropTracker account yet. Sign in at "
                "<https://www.droptracker.io> with Discord and add your RuneScape account, "
                "then press the button again.")
    given = [g for g in result["grants"] if g["role_id"] not in failed]
    lines = []
    if given:
        lines.append("You're all set:")
        lines += [f"- <@&{g['role_id']}> ({g['event']})" for g in given]
    if result["waiting"]:
        names = ", ".join(sorted({w["team"] for w in result["waiting"]}))
        lines.append(f"Your team's role ({names}) is still being set up. Give it a minute and try again.")
    if failed:
        lines.append("I couldn't give you one of your roles. Please let a staff member know.")
    if not lines:
        lines.append("You're not on a team for an event in this server right now. Once your clan "
                     "puts you on its roster you'll get the role automatically, or press this "
                     "button again.")
    return "\n".join(lines)
