"""When a member joined a clan: ``user_group_association.joined_at`` (web191a).

The column fills itself on insert (the database default), so every membership
created from now on carries our own date. Rows older than the column have
none, and a player can be on a clan's Wise Old Man roster long before they
have a row here (they installed the plugin later, or were provisioned later),
so the WOM roster sync, which already holds each membership's ``createdAt``,
moves a date back whenever WOM's is older than ours. It never moves one
forward: once we hold the earlier date, WOM is not consulted for it again.

Times are naive UTC, like the rest of the stats tables.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Dict, Iterable, List, Mapping, Optional, Tuple

from sqlalchemy import text


def _naive_utc(when) -> Optional[datetime]:
    if not isinstance(when, datetime):
        return None
    if when.tzinfo is not None:
        when = when.astimezone(timezone.utc).replace(tzinfo=None)
    return when.replace(microsecond=0)


def earlier_dates(rows: Iterable[Tuple[int, Optional[int], Optional[datetime]]],
                  wom_dates: Mapping[int, object]) -> List[Tuple[int, datetime]]:
    """``(association id, date)`` for the rows WOM dates earlier than we do.

    ``rows`` are ``(association id, player wom id, joined_at)``; ``wom_dates``
    is WOM's ``createdAt`` per player wom id. A row with no date of its own
    takes WOM's; a row with one keeps it unless WOM's is older.
    """
    out = []
    for assoc_id, wom_id, joined_at in rows:
        if wom_id is None:
            continue
        theirs = _naive_utc(wom_dates.get(int(wom_id)))
        if theirs is None:
            continue
        if joined_at is None or theirs < joined_at:
            out.append((int(assoc_id), theirs))
    return out


def apply_wom_join_dates(session, group_id: int, wom_dates: Mapping[int, object]) -> int:
    """Move this clan's join dates back to WOM's where WOM's are older.
    Returns how many rows changed. The caller commits."""
    if not wom_dates:
        return 0
    rows = session.execute(text(
        "SELECT a.id, p.wom_id, a.joined_at FROM user_group_association a "
        "JOIN players p ON p.player_id = a.player_id WHERE a.group_id = :g"), {"g": int(group_id)}).fetchall()
    changes = earlier_dates(rows, wom_dates)
    for assoc_id, when in changes:
        session.execute(text("UPDATE user_group_association SET joined_at = :at WHERE id = :id"),
                        {"at": when, "id": assoc_id})
    return len(changes)


def join_dates(session, group_id: int) -> Dict[int, datetime]:
    """``{player_id: joined_at}`` for the members whose date we know. Empty
    when the column does not exist yet, so callers fall back as before."""
    try:
        rows = session.execute(text(
            "SELECT player_id, MIN(joined_at) FROM user_group_association "
            "WHERE group_id = :g AND player_id IS NOT NULL AND joined_at IS NOT NULL "
            "GROUP BY player_id"), {"g": int(group_id)}).fetchall()
    except Exception:
        return {}           # the column is not there yet (web191a not applied)
    return {int(player_id): when for player_id, when in rows}
