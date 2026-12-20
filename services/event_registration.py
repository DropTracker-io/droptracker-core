"""Clans asking to join a global event from its event server (web185a).

The DropTracker Invitational keeps a #register-my-group channel with a
"Register my group" button (services/event_server_discord.py). A clan leader
presses it, picks their clan, and gets a private thread with the event staff.
Staff approve or decline from the card in that thread:

* approve puts the clan straight on the event as ``accepted`` (they asked, so
  there is no separate invite to answer) and gives it its one team, exactly as
  accepting an invite on the site does. The team's role and channel in the
  server then follow from the usual team Discord sync.
* decline writes nothing; the thread stays open for the conversation.

Everything here is DB-only and the caller commits, apart from :func:`approve`,
which commits itself because the syncs it runs expect a settled row.
"""
from __future__ import annotations

from datetime import datetime

REGISTER_BUTTON_ID = "evreg:start"
PICK_ID = "evreg:pick"
APPROVE_PREFIX = "evreg:ok:"
DECLINE_PREFIX = "evreg:no:"

OPEN_EVENT_STATUSES = ("draft", "active")


def open_events(session, guild_id) -> list:
    """Global clan-vs-clan events running in this server that can still take
    clans: staff-hosted, draft or active, and not past their end."""
    from db import Event

    now = datetime.now()
    rows = (
        session.query(Event)
        .filter(Event.discord_guild_id == str(guild_id),
                Event.group_id.is_(None),
                Event.mode == "clan_vs_clan",
                Event.status.in_(OPEN_EVENT_STATUSES))
        .order_by(Event.id.asc())
        .all()
    )
    return [ev for ev in rows if not (getattr(ev, "ends_at", None) and ev.ends_at <= now)]


def linked_user(session, discord_id):
    from db import User

    return session.query(User).filter(User.discord_id == str(discord_id)).first()


def leader_groups(session, user) -> list[tuple[int, str]]:
    """``[(group_id, name)]`` for the clans this user leads: owner, admin or
    event manager, the same people who may answer an invite on the site."""
    from db import Group
    from web_api.routes.event_participants import _admin_group_ids

    ids = _admin_group_ids(session, user.user_id)
    if ids is None:  # site staff: every group. Offer the ones they belong to.
        ids = {g.group_id for g in (user.groups or [])}
    ids = {int(i) for i in ids if i}
    ids.discard(2)  # the global group is not a clan
    if not ids:
        return []
    rows = (session.query(Group.group_id, Group.group_name)
            .filter(Group.group_id.in_(ids))
            .order_by(Group.group_name.asc())
            .all())
    return [(int(gid), name or f"Group {gid}") for gid, name in rows]


def participation(session, event_id: int, group_id: int):
    """The clan's row on the event, if any (its ``status`` says where it stands)."""
    from db import EventGroup

    return (session.query(EventGroup)
            .filter(EventGroup.event_id == event_id, EventGroup.group_id == group_id)
            .first())


def group_name(session, group_id: int) -> str:
    from db import Group

    row = session.query(Group.group_name).filter(Group.group_id == group_id).first()
    return (row[0] if row and row[0] else None) or f"Group {group_id}"


def approve(session, event, group_id: int, actor_user_id) -> str:
    """Put the clan on the event. Returns ``"approved"`` or ``"already"``."""
    from db import AuditLog, EventGroup, EventTeam
    from services.event_scheduled_events import sync_event_guilds
    from services.event_team_discord import sync_event_team_discord

    row = participation(session, event.id, group_id)
    before = row.status if row is not None else None
    if before == "accepted":
        return "already"
    if row is None:
        row = EventGroup(event_id=event.id, group_id=group_id, role="opponent",
                         status="accepted", invited_by_user_id=actor_user_id)
        session.add(row)
    else:
        row.status = "accepted"
    row.responded_at = datetime.now()

    has_team = (session.query(EventTeam.id)
                .filter(EventTeam.event_id == event.id, EventTeam.group_id == group_id)
                .first())
    if has_team is None:
        session.add(EventTeam(event_id=event.id, name=group_name(session, group_id)[:80],
                              score=0, group_id=group_id))
    session.add(AuditLog(
        actor_user_id=actor_user_id, group_id=group_id, event_id=event.id,
        action="event.participant.register_approve",
        target=f"web_events.{event.id}.group.{group_id}",
        before=before, after="accepted",
    ))
    session.flush()
    sync_event_team_discord(session, event)
    sync_event_guilds(session, event)
    session.commit()
    return "approved"


def thread_name(name: str) -> str:
    return f"register-{name}"[:90]


def request_card(*, group: str, group_id: int, event: str, event_id: int,
                 requester_id: str, outcome: str | None = None) -> dict:
    """The card at the top of a request thread. ``outcome`` is the line that
    replaces the buttons once staff have answered."""
    from utils.site_urls import event_url, group_url

    lines = [
        f"<@{requester_id}> would like **{group}** to join **{event}**.",
        "",
        f"Clan page: {group_url(group_id)}",
        f"Event: {event_url(event_id)}",
    ]
    embed = {"title": f"{group}: registration", "description": "\n".join(lines), "color": 0xD4A63A}
    if outcome:
        embed["fields"] = [{"name": "Outcome", "value": outcome, "inline": False}]
        return {"embeds": [embed], "components": []}
    key = f"{event_id}:{group_id}:{requester_id}"
    return {"embeds": [embed], "components": [{"type": 1, "components": [
        {"type": 2, "style": 3, "label": "Approve", "custom_id": APPROVE_PREFIX + key},
        {"type": 2, "style": 4, "label": "Decline", "custom_id": DECLINE_PREFIX + key},
    ]}]}


def parse_decision(custom_id: str):
    """``evreg:ok:<event>:<group>:<requester>`` -> (approve?, event, group, requester)."""
    for prefix, ok in ((APPROVE_PREFIX, True), (DECLINE_PREFIX, False)):
        if custom_id.startswith(prefix):
            parts = custom_id[len(prefix):].split(":")
            if len(parts) == 3 and all(p.isdigit() for p in parts):
                return ok, int(parts[0]), int(parts[1]), parts[2]
    return None
