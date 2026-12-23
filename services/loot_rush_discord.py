"""Read-only Discord views over the same Loot Rush snapshots as the website."""

from __future__ import annotations

import re

from utils.i18n import tr

PAGE_SIZE = 10


def safe_name(value):
    """Keep user-provided labels on one line, outside mentions, links and layout tokens."""
    name = " ".join(str(value or "").split())[:80] or "—"
    name = name.translate(str.maketrans({"@": "＠", "<": "‹", ">": "›", "{": "(", "}": ")"}))
    return re.sub(r"([\x5c*_`~|\[\]#])", r"\\\1", name)


def _summary(rules, pending, loc, paused=False):
    parts = [
        tr("Jackpot · largest drop", loc)
        if rules["ranking"] == "largest_drop"
        else tr("Loot Rush · total GP", loc),
        tr("Teams", loc) if rules["competitors"] == "team" else tr("Players", loc),
        tr("Recorded shares", loc)
        if rules["credit"] == "recorded_shares"
        else tr("Full value to looter", loc),
        tr("Scoring paused", loc) if paused else tr("All tracked sources", loc)
        if rules["sources"]["mode"] == "all"
        else tr("Selected bosses", loc),
    ]
    if pending:
        parts.append(tr("{count} pending review", loc, count=pending))
    return " • ".join(parts)


def board_view(session, event, loc="en", *, offset=0, limit=10):
    """No task scores, recalculation or fallback to provisional results after close."""
    from db.models import EventLootRush
    from services.loot_rush_runtime import standings

    snapshot = standings(session, event)
    if not snapshot:
        row = session.get(EventLootRush, event.id)
        summary = _summary(row.config, 0, loc) if row else tr("Loot Rush", loc)
        return summary, [{"loot_rush_line": tr("Standings unavailable.", loc)}], 0
    rules = snapshot["rules"]
    count = sum(row["rank"] is not None for row in snapshot["standings"])
    summary = _summary(rules, snapshot["pending_count"], loc, snapshot.get("paused"))
    rows = []
    for row in snapshot["standings"][offset : offset + limit]:
        rank = row["rank"]
        if rank is None:
            break
        medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(rank, f"`#{rank}`")
        gp = int(row["gp"])
        name = safe_name(row["name"])
        rows.append({"loot_rush_line": f"{medal} **{name}** — `{gp:,} GP`"})
    if not rows:
        rows = [{"loot_rush_line": tr("No qualifying drops.", loc)}]
    return summary, rows, count


def announcement(session, event, loc, data):
    """Enrich only the normal event destination payload, never the queue record."""
    summary, rows, _ = board_view(session, event, loc, limit=5)
    data["event_name"] = safe_name(event.name)
    data["loot_rush"] = True
    data["competition_metric_line"] = f"{summary}\n`/loot-rush event_id:{event.id}`"
    data.pop("team_count", None)
    return rows


def lines(rows, limit):
    """Bound even custom top-N layouts to one Discord embed field."""
    result = []
    for row in rows[:limit]:
        line = row["loot_rush_line"]
        if len("\n".join([*result, line]).encode("utf-16-le")) > 2048:
            break
        result.append(line)
    return "\n".join(result)


def _eligible_event(session, guild_id, discord_id, event_id):
    from sqlalchemy import or_, select

    from db.models import Event, GroupAdmin, Guild, Player, User
    from db.models.associations import user_group_association as memberships

    if not guild_id or not discord_id:
        return None
    guild = str(guild_id)
    viewer = session.scalar(select(User.user_id).where(User.discord_id == str(discord_id)))
    visible = Event.visibility == "public"
    if viewer is not None:
        owned = select(Player.player_id).where(Player.user_id == viewer)
        groups = select(memberships.c.group_id).where(
            or_(memberships.c.user_id == viewer, memberships.c.player_id.in_(owned))
        )
        admins = select(GroupAdmin.group_id).where(GroupAdmin.user_id == viewer)
        visible = or_(visible, Event.group_id.in_(groups), Event.group_id.in_(admins))
    stmt = (
        select(Event)
        .join(Guild, Guild.group_id == Event.group_id)
        .where(
            Guild.guild_id == guild,
            Event.kind == "loot_rush",
            Event.mode == "standard",
            or_(Event.discord_guild_id.is_(None), Event.discord_guild_id == guild),
            visible,
        )
    )
    if event_id is not None:
        stmt = stmt.where(Event.id == event_id, Event.status.in_(("active", "past")))
    else:
        stmt = stmt.where(Event.status == "active").order_by(
            Event.starts_at.desc(), Event.id.desc()
        )
    return session.scalar(stmt.limit(1))


def command_view(session, guild_id, discord_id, event_id, page, loc):
    from services.event_notifications import event_url

    if type(page) is not int or not 1 <= page <= 2**31 - 1:
        return None
    if event_id is not None and (type(event_id) is not int or not 1 <= event_id <= 2**31 - 1):
        return None
    event = _eligible_event(session, guild_id, discord_id, event_id)
    if event is None:
        return None
    offset = (page - 1) * PAGE_SIZE
    summary, rows, count = board_view(session, event, loc, offset=offset, limit=PAGE_SIZE)
    if offset and offset >= count:
        return None
    pages = max(1, (count + PAGE_SIZE - 1) // PAGE_SIZE)
    status = (
        tr("Final standings", loc) if event.status == "past" else tr("Provisional standings", loc)
    )
    return {
        "title": f"{safe_name(event.name)} · #{event.id}",
        "description": f"**{status}** · {tr('Page', loc)} {page}/{pages}\n{summary}\n\n"
        + "\n".join(r["loot_rush_line"] for r in rows)
        + f"\n\n[{tr('Full standings', loc)}]({event_url(event.id)})",
        "url": event_url(event.id),
    }


def load_command(guild_id, discord_id, event_id, page, loc):
    from db.models.base import db_session

    with db_session() as session:
        return command_view(session, guild_id, discord_id, event_id, page, loc)
